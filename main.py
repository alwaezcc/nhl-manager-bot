import logging
import os
import sqlite3
from pathlib import Path

import discord
from discord import app_commands
from dotenv import load_dotenv


# -------------------- CONFIG --------------------
BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
# On Railway, an attached volume sets RAILWAY_VOLUME_MOUNT_PATH; locally the DB stays beside main.py.
DB_PATH = Path(os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or BASE_DIR) / "ideas.sqlite3"
load_dotenv(ENV_PATH, override=True)


def env_int(name: str, default: int = 0) -> int:
    raw_value = os.getenv(name, str(default)).strip()
    try:
        return int(raw_value or default)
    except ValueError as exc:
        raise RuntimeError(f"{name} must contain a numeric Discord ID (or 0).") from exc


TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
GUILD_ID = env_int("GUILD_ID")
IDEAS_FORUM_ID = env_int("IDEAS_FORUM_ID")
STAFF_ROLE_ID = env_int("STAFF_ROLE_ID")

if not TOKEN:
    raise RuntimeError(
        f"DISCORD_TOKEN is missing. Create a .env file beside main.py: {ENV_PATH}"
    )

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("nhl_manager")


# -------------------- DATABASE --------------------
def init_database() -> None:
    with sqlite3.connect(DB_PATH) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS ideas (
                thread_id INTEGER PRIMARY KEY,
                guild_id INTEGER NOT NULL,
                owner_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'open',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        connection.commit()


def save_idea(thread_id: int, guild_id: int, owner_id: int, title: str) -> None:
    with sqlite3.connect(DB_PATH) as connection:
        connection.execute(
            "INSERT OR REPLACE INTO ideas (thread_id, guild_id, owner_id, title, status) VALUES (?, ?, ?, ?, 'open')",
            (thread_id, guild_id, owner_id, title),
        )
        connection.commit()


def get_idea(thread_id: int):
    with sqlite3.connect(DB_PATH) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            "SELECT thread_id, guild_id, owner_id, title, status FROM ideas WHERE thread_id = ?",
            (thread_id,),
        ).fetchone()
        return dict(row) if row else None


def set_idea_status(thread_id: int, status: str) -> None:
    with sqlite3.connect(DB_PATH) as connection:
        connection.execute(
            "UPDATE ideas SET status = ? WHERE thread_id = ?",
            (status, thread_id),
        )
        connection.commit()


def delete_idea_record(thread_id: int) -> None:
    with sqlite3.connect(DB_PATH) as connection:
        connection.execute("DELETE FROM ideas WHERE thread_id = ?", (thread_id,))
        connection.commit()


# -------------------- PERMISSIONS / HELPERS --------------------
def is_staff(member: discord.Member) -> bool:
    permissions = member.guild_permissions
    if (
        permissions.administrator
        or permissions.manage_guild
        or permissions.manage_threads
        or permissions.manage_channels
    ):
        return True

    return bool(STAFF_ROLE_ID and any(role.id == STAFF_ROLE_ID for role in member.roles))


async def ephemeral(interaction: discord.Interaction, message: str) -> None:
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


def clean_forum_title(value: str) -> str:
    """Keep a readable post title while removing newlines and excess whitespace."""
    title = " ".join(value.strip().split())
    title = title.replace("@everyone", "＠everyone").replace("@here", "＠here")
    return title[:100].strip() or "New game idea"


async def get_idea_thread(interaction: discord.Interaction):
    thread = interaction.channel
    if not isinstance(thread, discord.Thread):
        await ephemeral(interaction, "Эта кнопка работает только внутри ветки с идеей.")
        return None

    if thread.parent_id != IDEAS_FORUM_ID:
        await ephemeral(interaction, "Эта ветка не относится к форуму игровых идей.")
        return None

    idea = get_idea(thread.id)
    if idea is None:
        await ephemeral(interaction, "Не удалось найти запись об этой идее в базе данных.")
        return None

    member = interaction.user
    if not isinstance(member, discord.Member):
        await ephemeral(interaction, "Не удалось проверить участника сервера.")
        return None

    if member.id != idea["owner_id"] and not is_staff(member):
        await ephemeral(interaction, "Это действие доступно автору идеи или модераторам.")
        return None

    return thread, idea, member


# -------------------- PERSISTENT IDEA BUTTONS --------------------
class IdeaThreadView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Close discussion",
        style=discord.ButtonStyle.secondary,
        emoji="🔒",
        custom_id="nhl_manager:close_idea_thread",
    )
    async def close_idea(self, interaction: discord.Interaction, button: discord.ui.Button):
        context = await get_idea_thread(interaction)
        if context is None:
            return

        thread, idea, _member = context
        if idea["status"] == "closed":
            await ephemeral(interaction, "Обсуждение уже закрыто.")
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            await thread.edit(
                archived=True,
                locked=True,
                reason=f"Game idea closed by {interaction.user} ({interaction.user.id})",
            )
            set_idea_status(thread.id, "closed")
            await interaction.followup.send("Обсуждение закрыто и архивировано.", ephemeral=True)
        except discord.Forbidden:
            await interaction.followup.send(
                "Не хватает права **Manage Threads** у бота.", ephemeral=True
            )
        except discord.HTTPException:
            logger.exception("Could not close idea thread %s", thread.id)
            await interaction.followup.send(
                "Discord не смог закрыть ветку. Подробности смотри в консоли PyCharm.",
                ephemeral=True,
            )

    @discord.ui.button(
        label="Reopen discussion",
        style=discord.ButtonStyle.success,
        emoji="🔓",
        custom_id="nhl_manager:reopen_idea_thread",
    )
    async def reopen_idea(self, interaction: discord.Interaction, button: discord.ui.Button):
        context = await get_idea_thread(interaction)
        if context is None:
            return

        thread, idea, member = context
        if idea["status"] == "open":
            await ephemeral(interaction, "Обсуждение уже открыто.")
            return

        # Reopening an archived/locked forum post is a moderation action.
        if not is_staff(member):
            await ephemeral(interaction, "Повторно открывать архивированные идеи могут только модераторы.")
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            await thread.edit(
                archived=False,
                locked=False,
                reason=f"Game idea reopened by {interaction.user} ({interaction.user.id})",
            )
            set_idea_status(thread.id, "open")
            await interaction.followup.send("Обсуждение снова открыто.", ephemeral=True)
        except discord.Forbidden:
            await interaction.followup.send(
                "Не хватает права **Manage Threads** у бота.", ephemeral=True
            )
        except discord.HTTPException:
            logger.exception("Could not reopen idea thread %s", thread.id)
            await interaction.followup.send(
                "Discord не смог открыть ветку. Подробности смотри в консоли PyCharm.",
                ephemeral=True,
            )

    @discord.ui.button(
        label="Delete idea",
        style=discord.ButtonStyle.danger,
        emoji="🗑️",
        custom_id="nhl_manager:delete_idea_thread",
    )
    async def delete_idea(self, interaction: discord.Interaction, button: discord.ui.Button):
        thread = interaction.channel
        member = interaction.user

        if not isinstance(thread, discord.Thread) or thread.parent_id != IDEAS_FORUM_ID:
            await ephemeral(interaction, "Эта кнопка работает только внутри ветки игровых идей.")
            return

        if not isinstance(member, discord.Member) or not is_staff(member):
            await ephemeral(interaction, "Удалять идеи могут только модераторы.")
            return

        idea = get_idea(thread.id)
        if idea is None:
            await ephemeral(interaction, "Идея не найдена в базе данных.")
            return
        if idea["status"] != "closed":
            await ephemeral(interaction, "Сначала закрой обсуждение, затем удаляй идею.")
            return

        await interaction.response.send_message("Идея удаляется…", ephemeral=True)
        try:
            await thread.delete(reason=f"Game idea deleted by {interaction.user} ({interaction.user.id})")
            delete_idea_record(thread.id)
        except discord.Forbidden:
            logger.exception("Missing Manage Threads permission to delete thread %s", thread.id)
        except discord.HTTPException:
            logger.exception("Could not delete idea thread %s", thread.id)


# -------------------- IDEA FORM --------------------
class IdeaModal(discord.ui.Modal, title="Submit a Game Idea"):
    idea_title = discord.ui.TextInput(
        label="Idea title",
        placeholder="Example: Add new cars",
        min_length=3,
        max_length=100,
        required=True,
    )
    idea_description = discord.ui.TextInput(
        label="Describe your idea",
        placeholder="Explain how it should work and why it would improve the game...",
        style=discord.TextStyle.paragraph,
        min_length=10,
        max_length=1500,
        required=True,
    )

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)

        guild = interaction.guild
        user = interaction.user
        if guild is None or not isinstance(user, discord.Member):
            await interaction.followup.send("Форму можно отправить только на сервере.", ephemeral=True)
            return

        forum = guild.get_channel(IDEAS_FORUM_ID)
        if not isinstance(forum, discord.ForumChannel):
            await interaction.followup.send(
                "Не найден Forum Channel. Проверь IDEAS_FORUM_ID в файле .env: нужен ID именно форум-канала.",
                ephemeral=True,
            )
            return

        bot_member = guild.me
        if bot_member is None:
            await interaction.followup.send("Не удалось определить участника-бота на сервере.", ephemeral=True)
            return

        permissions = forum.permissions_for(bot_member)
        missing = []
        if not permissions.view_channel:
            missing.append("View Channel")
        if not permissions.send_messages:
            missing.append("Send Messages")
        if not permissions.embed_links:
            missing.append("Embed Links")
        if not permissions.manage_threads:
            missing.append("Manage Threads (для закрытия, открытия и удаления идей)")

        if missing:
            await interaction.followup.send(
                "У бота не хватает прав в форум-канале: " + ", ".join(missing),
                ephemeral=True,
            )
            return

        title = clean_forum_title(self.idea_title.value)
        description = self.idea_description.value.strip()

        embed = discord.Embed(
            title=f"💡 {title}",
            description=description,
            color=discord.Color.blurple(),
            timestamp=discord.utils.utcnow(),
        )
        embed.add_field(name="Submitted by", value=user.mention, inline=True)
        embed.add_field(name="Status", value="Open for discussion", inline=True)
        embed.set_footer(text="NHL Manager • Community Ideas")

        try:
            thread, _starter_message = await forum.create_thread(
                name=title,
                content="💡 **New game idea** — share constructive feedback in the discussion below.",
                embed=embed,
                view=IdeaThreadView(),
                allowed_mentions=discord.AllowedMentions.none(),
                reason=f"Game idea submitted by {user} ({user.id})",
            )
            save_idea(thread.id, guild.id, user.id, title)
            await interaction.followup.send(
                f"Готово! Твоя идея опубликована в форуме: {thread.mention}",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            logger.info("Created public idea thread %s by user %s", thread.id, user.id)
        except discord.Forbidden:
            logger.exception("Discord denied forum post creation")
            await interaction.followup.send(
                "Discord отказал в создании поста. Проверь права **View Channel**, **Send Messages**, **Embed Links** и **Manage Threads** в форум-канале.",
                ephemeral=True,
            )
        except discord.HTTPException:
            logger.exception("Discord API error while creating forum post")
            await interaction.followup.send(
                "Discord вернул ошибку при создании поста. Подробности есть в консоли PyCharm.",
                ephemeral=True,
            )


class IdeaPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Submit an Idea",
        style=discord.ButtonStyle.primary,
        emoji="💡",
        custom_id="nhl_manager:submit_forum_idea",
    )
    async def submit_idea(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(IdeaModal())


# -------------------- DISCORD CLIENT --------------------
class IdeaBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        init_database()
        self.add_view(IdeaPanelView())
        self.add_view(IdeaThreadView())

        if GUILD_ID:
            guild_object = discord.Object(id=GUILD_ID)
            self.tree.copy_global_to(guild=guild_object)
            synced = await self.tree.sync(guild=guild_object)
            logger.info("Synced %s slash commands to guild %s", len(synced), GUILD_ID)
        else:
            synced = await self.tree.sync()
            logger.info("Synced %s global slash commands", len(synced))


bot = IdeaBot()


@bot.tree.command(name="ping", description="Check whether NHL Manager is online")
@app_commands.guild_only()
async def ping(interaction: discord.Interaction):
    await interaction.response.send_message("Pong! 🏓 NHL Manager is online.", ephemeral=True)


@bot.tree.command(name="idea-panel", description="Post the game ideas submission panel")
@app_commands.guild_only()
async def idea_panel(interaction: discord.Interaction):
    member = interaction.user
    if not isinstance(member, discord.Member) or not (
        member.guild_permissions.manage_guild or member.guild_permissions.administrator
    ):
        await interaction.response.send_message(
            "Для публикации панели нужно разрешение Manage Server.",
            ephemeral=True,
        )
        return

    guild = interaction.guild
    forum = guild.get_channel(IDEAS_FORUM_ID) if guild else None
    if not isinstance(forum, discord.ForumChannel):
        await interaction.response.send_message(
            "Сначала создай Forum Channel (например, #game-ideas), скопируй его ID и укажи в IDEAS_FORUM_ID в файле .env.",
            ephemeral=True,
        )
        return

    embed = discord.Embed(
        title="💡 Game Ideas & Suggestions",
        description=(
            "Have an idea that could make our game better? We'd love to hear it!\n\n"
            "Press **Submit an Idea** below and fill in the title and description. "
            "Your idea will be published as a **public forum post**, where the community can discuss it.\n\n"
            "Please submit one idea per post and keep the discussion constructive."
        ),
        color=discord.Color.blurple(),
    )
    embed.add_field(name="Where ideas are posted", value=forum.mention, inline=False)
    embed.set_footer(text="NHL Manager • Community Feedback")

    await interaction.response.send_message(embed=embed, view=IdeaPanelView())


@bot.tree.command(name="idea-reopen", description="Reopen an archived game idea")
@app_commands.guild_only()
@app_commands.describe(thread_id="ID публичной ветки (forum post), которую нужно открыть")
async def idea_reopen(interaction: discord.Interaction, thread_id: str):
    member = interaction.user
    if not isinstance(member, discord.Member) or not is_staff(member):
        await interaction.response.send_message(
            "Эта команда доступна только модераторам.", ephemeral=True
        )
        return

    try:
        target_id = int(thread_id.strip())
    except ValueError:
        await interaction.response.send_message("Укажи ID ветки только цифрами.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        thread = await bot.fetch_channel(target_id)
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        await interaction.followup.send("Не удалось найти эту ветку или получить к ней доступ.", ephemeral=True)
        return

    if not isinstance(thread, discord.Thread) or thread.parent_id != IDEAS_FORUM_ID:
        await interaction.followup.send("Указанный ID не принадлежит посту в форуме игровых идей.", ephemeral=True)
        return

    idea = get_idea(thread.id)
    if idea is None:
        await interaction.followup.send("Эта идея отсутствует в базе данных бота.", ephemeral=True)
        return

    try:
        await thread.edit(
            archived=False,
            locked=False,
            reason=f"Game idea reopened by {interaction.user} ({interaction.user.id})",
        )
        set_idea_status(thread.id, "open")
        await interaction.followup.send(f"Обсуждение снова открыто: {thread.mention}", ephemeral=True)
    except discord.Forbidden:
        await interaction.followup.send("У бота не хватает права Manage Threads.", ephemeral=True)
    except discord.HTTPException:
        logger.exception("Could not reopen forum idea %s", thread.id)
        await interaction.followup.send("Не удалось открыть ветку. Посмотри лог PyCharm.", ephemeral=True)


@bot.tree.command(name="idea-delete", description="Delete a closed game idea")
@app_commands.guild_only()
@app_commands.describe(thread_id="ID закрытой ветки (forum post), которую нужно удалить")
async def idea_delete(interaction: discord.Interaction, thread_id: str):
    member = interaction.user
    if not isinstance(member, discord.Member) or not is_staff(member):
        await interaction.response.send_message(
            "Эта команда доступна только модераторам.", ephemeral=True
        )
        return

    try:
        target_id = int(thread_id.strip())
    except ValueError:
        await interaction.response.send_message("Укажи ID ветки только цифрами.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        thread = await bot.fetch_channel(target_id)
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        await interaction.followup.send("Не удалось найти эту ветку или получить к ней доступ.", ephemeral=True)
        return

    if not isinstance(thread, discord.Thread) or thread.parent_id != IDEAS_FORUM_ID:
        await interaction.followup.send("Указанный ID не принадлежит посту в форуме игровых идей.", ephemeral=True)
        return

    idea = get_idea(thread.id)
    if idea is None:
        await interaction.followup.send("Эта идея отсутствует в базе данных бота.", ephemeral=True)
        return
    if idea["status"] != "closed":
        await interaction.followup.send("Сначала закрой обсуждение, затем удаляй идею.", ephemeral=True)
        return

    try:
        await thread.delete(reason=f"Game idea deleted by {interaction.user} ({interaction.user.id})")
        delete_idea_record(thread.id)
        await interaction.followup.send("Закрытая идея удалена.", ephemeral=True)
    except discord.Forbidden:
        await interaction.followup.send("У бота не хватает права Manage Threads.", ephemeral=True)
    except discord.HTTPException:
        logger.exception("Could not delete forum idea %s", thread.id)
        await interaction.followup.send("Не удалось удалить ветку. Посмотри лог PyCharm.", ephemeral=True)


@bot.event
async def on_ready():
    logger.info("Bot is online as %s", bot.user)


if __name__ == "__main__":
    bot.run(TOKEN)
