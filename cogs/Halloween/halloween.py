from __future__ import annotations

import asyncio
import itertools
import logging
import random
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from discord import (
    Color,
    Embed,
    Forbidden,
    Member,
    TextChannel,
    app_commands,
    utils,
)
from discord.abc import GuildChannel
from discord.ext import commands, tasks
from sqlalchemy import desc, func, select
from sqlalchemy.exc import IntegrityError
from tabulate import tabulate

from .base import (
    CURSE_LENGTH,
    RARITY,
    REQUIRED_AMOUNT_TO_TRADE,
    TREAT_SPAWN_RATE,
    TRICK_OR_TREAT_CHANNEL,
    TRICK_OR_TREATER_LENGTH,
    TRICK_OR_TREATER_SPAWN_RATE,
    BaseTreat,
    fmt_loot,
    random_integer,
)
from .models import (
    Event,
    EventLog,
    Loot,
    OriginalName,
    Treat,
    TrickOrTreaterMessage,
)
from .views import HalloweenStartView, TradeModal, TreatsView, TrickOrTreaterView

if TYPE_CHECKING:
    from collections.abc import Sequence

    from discord import Guild, Interaction, Message, Reaction
    from discord.ext.commands import Context
    from snapcogs.bot import Bot

    from .base import (
        BaseLoot,
        CursedNames,
        Inventory,
        Rarity,
        RarityLiteral,
        TrickOrTreater,
    )


PATH = Path(__file__).parent
LOGGER = logging.getLogger(__name__)


def random_rarity(loot_rates: Rarity) -> Literal["common", "uncommon", "rare"]:
    rarity, weights = zip(*loot_rates.items(), strict=True)
    return random.choices(rarity, weights, k=1)[0]


def sort_loot(loot: Sequence[Loot]) -> list[Loot]:
    return sorted(loot, key=lambda x: (RARITY.index(x.rarity), x.name))


class Halloween(commands.Cog):
    """Cog for the Halloween event."""

    halloween = app_commands.Group(
        name="halloween",
        description="Halloween Event commands!",
        guild_only=True,
    )

    def __init__(self, bot: Bot) -> None:
        self.bot = bot

        with (PATH / "assets.toml").open("rb") as f:
            data = tomllib.load(f)
            self.rarity: Rarity = data["rarity"]
            self.blessed_rarity: Rarity = data["blessed_rarity"]
            self.trick_or_treaters: list[TrickOrTreater] = data["trick_or_treaters"]
            self.treats: list[BaseTreat] = [
                BaseTreat(**treat) for treat in data["treats"]
            ]
            self.cursed_names: CursedNames = data["cursed_names"]

        self.curse_tasks: dict[Member, asyncio.Task] = {}

        self.trick_or_treater_timer: int = 0

        self.halloween_start_view_added: bool = False

        self.increase_trick_or_treater_spawn_rate.start()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if not self.halloween_start_view_added:
            halloween_start_view = HalloweenStartView(self.bot)
            self.bot.add_view(halloween_start_view)
            self.halloween_start_view_added = True

    @tasks.loop(minutes=1)
    async def increase_trick_or_treater_spawn_rate(self) -> None:
        self.trick_or_treater_timer += 1

    @commands.Cog.listener(name="on_message")
    async def send_trick_or_treater(self, message: Message) -> None:
        """Randomly spawn a trick-or-treater when a message in sent.

        Trick-or-treaters will only spawn in the TRICK_OR_TREAT_CHANNEL,
        and if the message was sent by a member (not a bot).
        """
        if (
            message.channel.id != TRICK_OR_TREAT_CHANNEL
            or message.author.bot
            or message.interaction_metadata is not None
        ):
            return

        r = random_integer(TRICK_OR_TREATER_SPAWN_RATE)
        if r < self.trick_or_treater_timer:
            LOGGER.debug(
                f"Spawned Trick-or-treater at {utils.utcnow()} "
                f"({r=}, {self.trick_or_treater_timer=})"
            )
            # reset timer with cooldown
            self.trick_or_treater_timer = -TRICK_OR_TREATER_LENGTH
            trick_or_treater = random.choice(self.trick_or_treaters)
            requested_treat = random.choice(self.treats)
            channel = self.bot.get_channel(TRICK_OR_TREAT_CHANNEL)

            assert isinstance(channel, TextChannel)

            view = TrickOrTreaterView(
                self.bot,
                trick_or_treater,
                requested_treat,
            )

            view.message = await channel.send(view=view)
            LOGGER.info(f"Sent {trick_or_treater['name']} in {channel}.")

            await self._log_event(Event.SPAWN_TRICK_OR_TREATER, guild=channel.guild)

        else:
            LOGGER.debug(f"No spawn. {r=} {self.trick_or_treater_timer=}")

    @commands.Cog.listener(name="on_message")
    async def random_treat_drop(self, message: Message) -> None:
        """Add a reaction of a treat to a member's message.

        This will only add a treat if the message was sent by a member (not a bot)
        and is in the correct guild (not a DM, and in the TRICK_OR_TREAT_CHANNEL's
        guild).
        """
        trick_or_treat_channel = self.bot.get_channel(TRICK_OR_TREAT_CHANNEL)
        assert isinstance(trick_or_treat_channel, GuildChannel)
        if (
            message.author.bot
            or message.interaction_metadata is not None
            or message.channel.guild is None
            or message.guild != trick_or_treat_channel.guild
        ):
            return

        assert isinstance(message.author, Member)

        r = random.random()
        if r <= TREAT_SPAWN_RATE:
            LOGGER.debug(f"Setting treat drop to {message}")
            treat = self._get_random_treat()

            def check(reaction: Reaction, member: Member) -> bool:
                return (
                    member == message.author
                    and reaction.message.id == message.id
                    and reaction.emoji == treat.emoji
                )

            await message.add_reaction(treat.emoji)
            await self.bot.wait_for("reaction_add", check=check)

            await self._add_treat_to_inventory(treat, message.author)
            await message.clear_reaction(treat.emoji)

    @commands.command()
    @commands.is_owner()
    async def halloween_start(self, ctx: Context, channel: TextChannel) -> None:
        """Send the message to start the Halloween event.

        The message will be sent in the provided channel.
        This command is Owner only.

        Parameters
        ----------
        channel : TextChannel
            The channel to send the message in.

        """
        view = HalloweenStartView(self.bot)
        await channel.send(view=view)
        await ctx.message.add_reaction("✅")

    @halloween.command(name="loot")
    async def halloween_loot(self, interaction: Interaction[Bot]) -> None:
        """See the loot items you have collected."""
        assert isinstance(interaction.user, Member)

        loot = await self._get_member_loot(interaction.user)
        # split the loot in sub-lists by rarity
        loot_list = [
            sorted(item.name for item in loot if item.rarity == rarity)
            for rarity in RARITY
        ]

        # tabulate needs a list of ROWS, so we zip the lists that were split by rarity
        # and fill with empty values to have enough rows for the longest rarity list
        table_data: list[Sequence[str]] = list(
            itertools.zip_longest(
                *loot_list,
                fillvalue="",
            )
        )
        # create the table. maxcolwidths and tablefmt were chosen to allow sending
        # a full table in an embed and be under discord' length limit
        table = tabulate(
            table_data or loot_list,  # prevent error when there's no loot
            headers=[rarity.title() for rarity in RARITY],
            maxcolwidths=16,
            tablefmt="presto",
        )

        embed = Embed(
            title="Halloween Loot Inventory",
            description=f"```rst\n{table!s}\n```",
            color=Color.orange(),
        ).add_field(
            name="Completion",
            value=(
                "You have:\n"
                f"- {len(loot_list[0])}/{len(self.trick_or_treaters)} Commons\n"
                f"- {len(loot_list[1])}/{len(self.trick_or_treaters)} Uncommons\n"
                f"- {len(loot_list[2])}/{len(self.trick_or_treaters)} Rares\n"
                f"- {len(loot)}/{3 * len(self.trick_or_treaters)} Total!"
            ),
        )

        await interaction.response.send_message(
            embed=embed,
            ephemeral=True,
        )

    @halloween.command(name="trade")
    async def halloween_trade(self, interaction: Interaction[Bot]) -> None:
        """Trade the duplicated loot for rarer loot items."""
        assert isinstance(interaction.user, Member)

        loot = await self._get_member_loot(interaction.user)
        tradeable_loot = [
            item
            for item in loot
            if item.amount > REQUIRED_AMOUNT_TO_TRADE and item.rarity != "rare"
        ]

        if len(tradeable_loot) == 0:
            await interaction.response.send_message(
                "Not enough loot to trade up ☹️", ephemeral=True
            )
            return

        # make modal to select items to trade up
        modal = TradeModal(tradeable_loot)
        await interaction.response.send_modal(modal)
        await modal.wait()

        to_trade: list[str] = modal.loot_select.component.values  # ty: ignore[missing-attribute]

        trades_content: list[str] = []
        for traded in to_trade:
            tot_source = self._get_trick_or_treater_by_loot(traded)
            rarity_source = self._get_loot_rarity(traded, tot_source)

            rarity_up = RARITY[RARITY.index(rarity_source) + 1]
            trade_up: str = tot_source[rarity_up]

            trade_out: BaseLoot = {"name": traded, "rarity": rarity_source}
            trade_in: BaseLoot = {"name": trade_up, "rarity": rarity_up}

            trades_content.append(
                f"- {REQUIRED_AMOUNT_TO_TRADE} {fmt_loot(trade_out)} "
                f"➡️ 1 {fmt_loot(trade_in)}"
            )

            await self._remove_loot_from_member(
                trade_out,
                interaction.user,
                amount=REQUIRED_AMOUNT_TO_TRADE,
            )
            await self._add_loot_to_member(
                trade_in,
                interaction.user,
            )
            await self._log_event(Event.TRADE_LOOT, member=interaction.user)

        await modal.interaction.response.send_message(
            f"🔄️ Successfully traded:\n{'\n'.join(trades_content)}",
            ephemeral=True,
        )

    @halloween.command(name="treats")
    async def halloween_treats(self, interaction: Interaction[Bot]) -> None:
        """See the treats you have collected."""
        assert isinstance(interaction.user, Member)

        treats = await self._get_member_inventory(interaction.user)

        embed = Embed(
            title="Treats Inventory",
            description="\n".join(
                f"{treat.emoji} {treat.name} ({treat.amount})"
                for treat in treats
                if treat.amount > 0
            ),
            color=Color.orange(),
        ).add_field(
            name="Total:",
            value=f"{sum(treat.amount for treat in treats)} Treats",
        )

        await interaction.response.send_message(
            embed=embed,
            view=TreatsView(treats),
            ephemeral=True,
        )

    @halloween.command(name="scoreboard")
    async def halloween_scoreboard(self, interaction: Interaction[Bot]) -> None:
        """Display the members with the most loot."""
        assert interaction.guild is not None

        scores = await self._get_guild_scores(interaction.guild)

        table_data: list[tuple[int, int, str]] = []
        for rank, (user_id, amount) in enumerate(scores):
            member = interaction.guild.get_member(user_id)
            table_data.append(
                (
                    rank + 1,
                    amount,
                    member.display_name if member is not None else "Unknown member",
                )
            )

        table = tabulate(
            table_data,
            headers=["Rank", "Loots", "Member"],
            tablefmt="presto",
        )

        embed = Embed(
            title=f"Halloween Scoreboard • {interaction.guild.name}",
            description=f"```rst\n{table}\n```",
            color=Color.orange(),
        )

        await interaction.response.send_message(embed=embed, ephemeral=True)

    def _get_treat_by_name(self, treat_name: str) -> BaseTreat:
        """Convert a treat name (str) to a BaseTreat.

        Parameters
        ----------
        treat_name : str
            The name of the treat (all lowercase).

        Returns
        -------
        BaseTreat
            A BaseTreat dataclass instance.

        Raises
        ------
        ValueError
            The provided treat name does not match to a BaseTreat.

        """
        for treat in self.treats:
            if treat.name == treat_name:
                return treat

        msg = f"Unknown treat {treat_name}"
        raise ValueError(msg)

    def _get_trick_or_treater_by_loot(self, loot_name: str) -> TrickOrTreater:
        """Get the trick-or-treater that gives this loot item.

        Parameters
        ----------
        loot_name : str
            The name of the loot item.

        Returns
        -------
        TrickOrTreater
            The trick-or-treater that gives the loot item.

        Raises
        ------
        ValueError
            The loot item is not given by a trick-or-treater.

        """
        for trick_or_treater in self.trick_or_treaters:
            if loot_name in {trick_or_treater[rarity] for rarity in RARITY}:
                return trick_or_treater

        msg = f"No trick-or-treater has the loot {loot_name}"
        raise ValueError(msg)

    def _get_loot_rarity(
        self, loot_name: str, trick_or_treater: TrickOrTreater
    ) -> RarityLiteral:
        """Get the rarity of a loot item.

        Parameters
        ----------
        loot_name : str
            The name of the loot item.
        trick_or_treater : TrickOrTreater
            The trick-or-treater that gives the loot item.

        Returns
        -------
        str
            The rarity of the loot item.

        Raises
        ------
        ValueError
            The trick-or-treater does not give this loot item.

        """
        for rarity in RARITY:
            if trick_or_treater[rarity] == loot_name:
                return rarity

        msg = (
            f"No loot with name {loot_name} found for "
            f"trick-or-treater {trick_or_treater['name']}"
        )
        raise ValueError(msg)

    def _get_random_treat(self) -> BaseTreat:
        """Get a random BaseTreat.

        Returns
        -------
        BaseTreat
            The Random BaseTreat.

        """
        return random.choice(self.treats)

    def _get_random_loot(
        self, trick_or_treater: TrickOrTreater, *, blessed: bool = False
    ) -> BaseLoot:
        """Get a random loot item from the trick-or-treater.

        Loot items have a rarity, where common loot is more likely and uncommon,
        which is more likely than rare.

        Parameters
        ----------
        trick_or_treater : TrickOrTreater
            The trick-or-treater to get the loot from.
        blessed : bool, optional
            If the chances should be blessed, by default False

        Returns
        -------
        BaseLoot
            The random loot item.

        """
        rates = self.rarity if not blessed else self.blessed_rarity
        rarity = random_rarity(rates)
        name = trick_or_treater[rarity]

        return {"name": name, "rarity": rarity}

    def _get_random_cursed_name(self) -> str:
        """Get a random Cursed:tm: name.

        It gets the name by assembling a random first name, last name, and halloween
        themed emoji together.

        Returns
        -------
        str
            The cursed name.

        """
        first_name = random.choice(self.cursed_names["first_names"])
        last_name = random.choice(self.cursed_names["last_names"])
        emoji = random.choice(self.cursed_names["emojis"])
        return f"{first_name} {last_name} {emoji}"

    async def _give_normal_loot(
        self, member: Member, trick_or_treater: TrickOrTreater
    ) -> str:
        """Give a normal loot item.

        This is called when a user gives the requested treat to a trick-or-treater.

        Parameters
        ----------
        member : Member
            The member who receives the loot.
        trick_or_treater : TrickOrTreater
            The trick-or-treater to get the loot from

        Returns
        -------
        str
            A message to send back to the user.

        """
        loot = self._get_random_loot(trick_or_treater)
        await self._add_loot_to_member(loot, member)

        return f"Here's a {fmt_loot(loot)} as a gift!"

    async def _give_blessing(
        self, member: Member, trick_or_treater: TrickOrTreater
    ) -> str:
        """Give a blessed loot to the member.

        Give a higher rarity loot to the member and a treat, or two treats if
        they already have the loot item.

        Parameters
        ----------
        member : Member
            The member who receives the loot.
        trick_or_treater : TrickOrTreater
            The trick-or-treater to get the loot from

        Returns
        -------
        str
            A message to send back to the user.

        """
        loot = self._get_random_loot(trick_or_treater, blessed=True)
        treat = self._get_random_treat()
        await self._add_treat_to_inventory(treat, member)

        await self._add_loot_to_member(loot, member)

        return f"You can have my {fmt_loot(loot)} and {treat} as a gift!"

    async def _give_curse(self, member: Member) -> str:
        """Curse the member.

        Change the nickname of the member to something funny,
        and give them the Cursed role for 15 minutes.

        Parameters
        ----------
        member : Member
            The member who receives the loot.

        Returns
        -------
        str
            A message to send back to the user.

        """
        if (previous_task := self.curse_tasks.get(member)) is not None:
            LOGGER.debug(f"Canceling previous curse on {member}.")
            previous_task.cancel()

        cursed_name = self._get_random_cursed_name()
        task = asyncio.create_task(
            self._curse_task(
                member,
                cursed_name,
            )
        )

        self.curse_tasks[member] = task

        await self._log_event(Event.GET_CURSE, member=member)

        return cursed_name

    async def _curse_task(self, member: Member, cursed_name: str) -> None:
        """Do the curse mechanics.

        Parameters
        ----------
        member : Member
            The member to curse.
        cursed_name : str
            The nickname to give to the member.

        """
        LOGGER.debug(f"Cursing {member} for {CURSE_LENGTH} minutes with {cursed_name}.")
        cursed_role = utils.get(member.guild.roles, name="Cursed")
        bot_top_role = member.guild.me.top_role
        await self._save_member_display_name(member)
        try:
            await member.edit(nick=cursed_name)
        except Forbidden:
            LOGGER.warning(f"Could not change nickname of {member}, returning early")
            return

        if cursed_role and cursed_role < bot_top_role:
            await member.add_roles(cursed_role, reason="Halloween Curse!")
        elif cursed_role > bot_top_role:
            LOGGER.warning(
                "Cursed role is above the bot's top role, can't add it to members."
            )

        await asyncio.sleep(CURSE_LENGTH * 60)  # CURSE_LENGTH minutes

        LOGGER.debug(f"Resetting {member} to original nickname.")
        original_name = await self._get_member_display_name(member)
        await member.edit(nick=original_name)

        if cursed_role and cursed_role < bot_top_role:
            await member.remove_roles(cursed_role)
        elif cursed_role > bot_top_role:
            LOGGER.warning(
                "Cursed role is above the bot's top role, can't remove it from members."
            )

        del self.curse_tasks[member]

    async def _check_free_treats(self, member: Member) -> bool:
        """Check if the member can claim their free starting treats.

        If they have already claimed them, they cannot claim some again.

        Parameters
        ----------
        member : Member
            The member that tries to claim the treats

        Returns
        -------
        bool
            If the member is allowed to claim them.

        """
        async with self.bot.db.session() as session:
            check = await session.scalar(
                select(EventLog).filter_by(
                    guild_id=member.guild.id,
                    user_id=member.id,
                    event=Event.CLAIM_FREE_TREATS,
                )
            )

            # If check is None, the member has not claimed free treats,
            # therefore are allowed. If check is an instance of EventLog,
            # they have claimed the free treats already, therefore are not allowed.
            return check is None

    async def _add_treat_to_inventory(self, treat: BaseTreat, member: Member) -> None:
        """Add the treat to the member's treats inventory.

        Parameters
        ----------
        treat : BaseTreat
            The treat to add to the inventory.
        member : Member
            The member to add the treat to their inventory.

        """
        LOGGER.debug(f"Added 1 {treat} to {member}.")
        async with self.bot.db.session() as session, session.begin():
            # check if the member has the treat already
            treat_count = await session.scalar(
                select(Treat).filter_by(
                    name=treat.name,
                    guild_id=member.guild.id,
                    user_id=member.id,
                )
            )

            # if the member doesn't have it, create the entry with amount at 1
            if treat_count is None:
                treat_count = Treat(
                    name=treat.name,
                    emoji=treat.emoji,
                    guild_id=member.guild.id,
                    user_id=member.id,
                    amount=1,
                )
                session.add(treat_count)

            # if they do, increment by one
            else:
                treat_count.amount += 1

            await session.commit()

        await self._log_event(Event.COLLECT_TREAT, member=member)

    async def _remove_treat_from_inventory(
        self, treat: BaseTreat, member: Member
    ) -> None:
        """Remove the treat from the member's treats inventory.

        Parameters
        ----------
        treat : BaseTreat
            The treat to add to the inventory.
        member : Member
            The member to add the treat to their inventory.

        """
        LOGGER.debug(f"Removed 1 {treat} from {member}.")
        async with self.bot.db.session() as session, session.begin():
            treat_count = await session.scalar(
                select(Treat).filter_by(
                    name=treat.name,
                    guild_id=member.guild.id,
                    user_id=member.id,
                )
            )
            if treat_count is not None:
                treat_count.amount -= 1

            await session.commit()

        await self._log_event(Event.GIVE_TREAT, member=member)

    async def _get_member_inventory(self, member: Member) -> Inventory:
        """Get the treats inventory of the member.

        Parameters
        ----------
        member : Member
            The member to get the treats inventory from.

        Returns
        -------
        Inventory
            The treats inventory.

        """
        LOGGER.debug(f"Getting inventory of {member}.")
        async with self.bot.db.session() as session:
            inventory = await session.scalars(
                select(Treat)
                .order_by(Treat.name)
                .filter_by(guild_id=member.guild.id)
                .filter_by(user_id=member.id)
                .where(Treat.amount > 0)
            )
            return list(inventory)

    async def _mark_trick_or_treater_by_member(
        self, member: Member, message: Message
    ) -> None:
        """Mark a trick-or-treater as being given a treat by the member.

        This will prevent the member to give another treat to the same trick-or-treater.

        Parameters
        ----------
        member : Member
            The member giving the treat.
        message : Message
            The discord message containing the trick-or-treater.

        """
        LOGGER.debug(f"Marking {message} responded by {member}.")
        async with self.bot.db.session() as session, session.begin():
            log = TrickOrTreaterMessage(
                guild_id=member.guild.id,
                user_id=member.id,
                message_id=message.id,
            )
            session.add(log)
            await session.commit()

    async def _check_member_able_to_give(
        self, member: Member, message: Message
    ) -> bool:
        """Check if the member can give a treat to the trick-or-treater.

        Parameters
        ----------
        member : Member
            The member that tries to give a treat.
        message : Message
            The discord message containing the trick-or-treater.

        Returns
        -------
        bool
            If the member is allowed to give a treat.

        """
        LOGGER.debug(f"Checking if allowed to give treat to {message} by {member}.")
        async with self.bot.db.session() as session:
            check = await session.scalar(
                select(TrickOrTreaterMessage).filter_by(
                    guild_id=member.guild.id,
                    user_id=member.id,
                    message_id=message.id,
                )
            )

            # If check is None, the member has not given a treat yet,
            # therefore are allowed. If check is an instance of TrickOrTreaterLog,
            # they have given a treat already, therefore are not allowed again.
            return check is None

    async def _add_loot_to_member(self, loot: BaseLoot, member: Member) -> None:
        """Add the loot item to the member's loot inventory.

        Parameters
        ----------
        loot : BaseLoot
            The loot item to add to the inventory.
        member : Member
            The member to add the loot to their inventory

        """
        async with self.bot.db.session() as session, session.begin():
            loot_count = await session.scalar(
                select(Loot).filter_by(
                    guild_id=member.guild.id,
                    user_id=member.id,
                    name=loot["name"],
                    rarity=loot["rarity"],
                )
            )

            # if the member doesn't have it, create the entry with amount at 1
            if loot_count is None:
                loot_count = Loot(
                    name=loot["name"],
                    rarity=loot["rarity"],
                    guild_id=member.guild.id,
                    user_id=member.id,
                    amount=1,
                )
                session.add(loot_count)

            else:
                loot_count.amount += 1

            await session.commit()

        await self._log_event(Event.COLLECT_LOOT, member=member)

    async def _remove_loot_from_member(
        self, loot: BaseLoot, member: Member, amount: int = 1
    ) -> None:
        async with self.bot.db.session() as session, session.begin():
            loot_count = await session.scalar(
                select(Loot).filter_by(
                    name=loot["name"],
                    guild_id=member.guild.id,
                    user_id=member.id,
                )
            )
            if loot_count is not None:
                loot_count.amount -= amount

            await session.commit()

    async def _get_member_loot(self, member: Member) -> list[Loot]:
        """Get the loot inventory of the member.

        Parameters
        ----------
        member : Member
            The member to get the loot inventory from.

        Returns
        -------
        list[Loot]
            The loot inventory.

        """
        async with self.bot.db.session() as session:
            loot = await session.scalars(
                select(Loot).filter_by(
                    guild_id=member.guild.id,
                    user_id=member.id,
                )
            )

        return list(loot)

    async def _save_member_display_name(self, member: Member) -> None:
        """Save the original display name of the member.

        Parameters
        ----------
        member : Member
            The member to save the name from.

        """
        async with self.bot.db.session() as session, session.begin():
            session.add(
                OriginalName(
                    guild_id=member.guild.id,
                    user_id=member.id,
                    display_name=member.display_name,
                )
            )
            try:
                await session.commit()
            except IntegrityError:
                LOGGER.debug("Member has their display_name saved already, ignoring.")

    async def _get_member_display_name(self, member: Member) -> str:
        """Get the original display name of the member.

        Parameters
        ----------
        member : Member
            The member to get the name from.

        Returns
        -------
        str
            The original display name of the member.

        """
        async with self.bot.db.session() as session:
            original_name = await session.scalar(
                select(OriginalName.display_name).filter_by(
                    guild_id=member.guild.id,
                    user_id=member.id,
                )
            )

        # return the member's display_name in case it is not saved in the database
        return original_name or member.display_name

    async def _get_guild_scores(self, guild: Guild) -> list[tuple[int, int]]:
        """Get the scores for each member in the guild.

        The score is simply the number of loot items they have collected.

        Parameters
        ----------
        guild : Guild
            The guild to get the score of each member from.

        Returns
        -------
        list[tuple[int, int]]
            A list of (user_id, score) tuple.

        """
        async with self.bot.db.session() as session, session.begin():
            scores = await session.execute(
                select(Loot.user_id, func.count(Loot.user_id).label("amount"))
                # .filter_by(guild_id=guild.id)
                .filter(Loot.guild_id == guild.id)
                .group_by(Loot.user_id)
                .order_by(desc("amount"))
                .limit(20)
            )

        return list(scores)  # type: ignore[reportReturnType]

    async def _log_event(
        self,
        event_type: Event,
        *,
        member: Member | None = None,
        guild: Guild | None = None,
    ) -> None:
        """Log an event to the database.

        Note that the member and guild parameters are mutually exclusive.

        Parameters
        ----------
        event_type : Event
            The type of event to log.
        member : Member | None, optional
            The member that triggered the event, by default None.
            If the event is guild-wide, member will be None.
        guild : Guild | None, optional
            The guild that the event is from, by default None.
            If the event was triggered by a member, guild will be None.

        Raises
        ------
        ValueError
            The member and guild parameters are both provided.
        ValueError
            None of member or guild is provided.

        """
        if member is not None and guild is not None:
            msg = "member and guild cannot both be set."
            raise ValueError(msg)

        if member is None and guild is None:
            msg = "Please set either member or guild."
            raise ValueError(msg)

        if member is not None:
            guild = member.guild

        guild_id = member.guild.id if member is not None else guild.id  # ty: ignore[missing-union-attribute]

        async with self.bot.db.session() as session, session.begin():
            event_log = EventLog(
                event=event_type,
                guild_id=guild_id,
                user_id=member.id if member else None,
                created_at=utils.utcnow(),
            )
            session.add(event_log)
            await session.commit()
        LOGGER.debug(f"Logging event {event_type} at {event_log.created_at}.")
