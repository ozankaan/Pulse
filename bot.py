import discord
from discord import app_commands
from discord.ext import commands, tasks
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from openai import AsyncOpenAI
import json
import os
import asyncio
import random
import re
import time
import aiohttp
import urllib.parse

TOKEN = os.environ.get("DISCORD_BOT_TOKEN")

if not TOKEN:
    raise RuntimeError("DISCORD_BOT_TOKEN environment secret is not set.")

PRIMARY_OWNER_ID = 853997555649347606
SETUP_OWNER_ID = PRIMARY_OWNER_ID
SETUP_TEMPLATE_CODE = "7ChRhqGKp9Gq"

intents = discord.Intents.default()
intents.members = True
intents.bans = True
intents.message_content = True

bot = commands.Bot(command_prefix="?", intents=intents)
bot.remove_command("help")

WARNINGS_FILE = "warnings.json"
CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
HISTORY_FILE = "history.json"
GIVEAWAYS_FILE = "giveaways.json"
ECONOMY_FILE       = "economy.json"
INTERACTIONS_FILE  = "interactions.json"


# ── Persistence ────────────────────────────────────────────────────────────────

def load_warnings():
    if os.path.exists(WARNINGS_FILE):
        with open(WARNINGS_FILE, "r") as f:
            data = json.load(f)
        result = defaultdict(lambda: defaultdict(list))
        for guild_id, users in data.items():
            for user_id, warns in users.items():
                result[guild_id][user_id] = warns
        return result
    return defaultdict(lambda: defaultdict(list))


def save_warnings(data):
    with open(WARNINGS_FILE, "w") as f:
        json.dump({g: dict(u) for g, u in data.items()}, f, indent=2)


def load_config():
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, "r") as f:
            return json.load(f)
    return {}


def save_config(cfg):
    with open(CONFIG_FILE, "w") as f:
        json.dump(cfg, f, indent=2)


def load_history():
    if os.path.exists(HISTORY_FILE):
        with open(HISTORY_FILE, "r") as f:
            data = json.load(f)
        result = defaultdict(list)
        for uid, msgs in data.items():
            result[uid] = msgs
        return result
    return defaultdict(list)


def save_history(history):
    with open(HISTORY_FILE, "w") as f:
        json.dump(dict(history), f, indent=2)


def load_giveaways():
    if os.path.exists(GIVEAWAYS_FILE):
        with open(GIVEAWAYS_FILE, "r") as f:
            return json.load(f)
    return {}


def save_giveaways(data):
    with open(GIVEAWAYS_FILE, "w") as f:
        json.dump(data, f, indent=2)


def load_economy():
    if os.path.exists(ECONOMY_FILE):
        with open(ECONOMY_FILE, "r") as f:
            return json.load(f)
    return {}

def save_economy(data):
    with open(ECONOMY_FILE, "w") as f:
        json.dump(data, f, indent=2)

def get_balance(user_id: int) -> int:
    uid = str(user_id)
    if uid not in economy:
        economy[uid] = {"balance": 1000, "last_daily": None}
        save_economy(economy)
    return economy[uid]["balance"]

def update_balance(user_id: int, amount: int):
    uid = str(user_id)
    get_balance(user_id)          # ensure entry exists
    economy[uid]["balance"] = max(0, economy[uid]["balance"] + amount)
    save_economy(economy)
    return economy[uid]["balance"]


warn_data = load_warnings()
config = load_config()
appeal_server_link = config.get("appeal_server_link", "https://discord.gg/aKyWGZsrj")
active_giveaways = load_giveaways()   # {message_id: {...}}
giveaway_tasks: dict = {}             # {message_id: asyncio.Task}
economy = load_economy()


def load_interactions():
    defaults = {"kiss": {}, "hug": {}, "pet": {}, "fuck": {}, "ride": {}, "blowjob": {},
                "spank": {}, "lick": {}, "tease": {}, "anal": {}, "cum": {}, "yuri": {}}
    if os.path.exists(INTERACTIONS_FILE):
        with open(INTERACTIONS_FILE, "r") as f:
            data = json.load(f)
        for key in defaults:
            data.setdefault(key, {})
        return data
    return defaults

def save_interactions():
    with open(INTERACTIONS_FILE, "w") as f:
        json.dump(interactions, f, indent=2)

def get_interaction_count(action: str, giver_id: int, target_id: int) -> int:
    return interactions[action].get(str(giver_id), {}).get(str(target_id), 0)

def increment_interaction(action: str, giver_id: int, target_id: int) -> int:
    g, t = str(giver_id), str(target_id)
    interactions[action].setdefault(g, {})
    interactions[action][g][t] = interactions[action][g].get(t, 0) + 1
    save_interactions()
    # Return combined total: A→B plus B→A
    forward  = interactions[action].get(g, {}).get(t, 0)
    backward = interactions[action].get(t, {}).get(g, 0)
    return forward + backward

interactions = load_interactions()

openai_client = AsyncOpenAI(api_key=os.environ.get("OPENAI_API_KEY"))


# ── Helpers ────────────────────────────────────────────────────────────────────

def parse_duration(s: str):
    """Parse '1d2h30m' style strings into total seconds (int). Returns None if invalid."""
    total = 0
    current = ""
    for char in str(s).lower():
        if char.isdigit():
            current += char
        elif char in ('d', 'h', 'm', 's') and current:
            n = int(current)
            if char == 'd':
                total += n * 86400
            elif char == 'h':
                total += n * 3600
            elif char == 'm':
                total += n * 60
            elif char == 's':
                total += n
            current = ""
    return total if total > 0 else None


async def finish_giveaway(message_id: str, announce: bool = True):
    """Pick winners and close out a giveaway."""
    data = active_giveaways.get(message_id)
    if not data:
        return

    channel = bot.get_channel(int(data["channel_id"]))
    if not channel:
        active_giveaways.pop(message_id, None)
        save_giveaways(active_giveaways)
        return

    try:
        message = await channel.fetch_message(int(message_id))
    except discord.NotFound:
        active_giveaways.pop(message_id, None)
        save_giveaways(active_giveaways)
        return

    reaction = discord.utils.get(message.reactions, emoji="🎉")
    entrants = [u async for u in reaction.users() if not u.bot] if reaction else []

    embed = discord.Embed(title=f"🎉 {data['prize']}", color=discord.Color.greyple(),
                          timestamp=datetime.now(timezone.utc))
    embed.set_footer(text="Giveaway ended")
    embed.add_field(name="Hosted by", value=data["host"], inline=True)
    embed.add_field(name="Entries", value=str(len(entrants)), inline=True)

    if not entrants:
        embed.description = "No entries — no winner selected."
        await message.edit(embed=embed)
        if announce:
            await channel.send(f"🎉 The **{data['prize']}** giveaway ended with no entries.")
    else:
        count = min(data["winners"], len(entrants))
        winners = random.sample(entrants, count)
        mentions = ", ".join(w.mention for w in winners)
        embed.description = f"**Winner(s):** {mentions}"
        await message.edit(embed=embed)
        if announce:
            await channel.send(
                f"🎉 Congratulations {mentions}! You won **{data['prize']}**!\n"
                f"[Jump to giveaway]({message.jump_url})"
            )

    active_giveaways.pop(message_id, None)
    save_giveaways(active_giveaways)
    giveaway_tasks.pop(message_id, None)


async def schedule_giveaway(message_id: str, end_time: datetime):
    """Wait until end_time then finish the giveaway."""
    now = datetime.now(timezone.utc)
    delay = (end_time - now).total_seconds()
    if delay > 0:
        await asyncio.sleep(delay)
    await finish_giveaway(message_id)


async def send_log(guild, embed):
    guild_id = str(guild.id)
    channel_id = config.get(guild_id, {}).get("log_channel")
    if not channel_id:
        return
    try:
        channel = guild.get_channel(int(channel_id))
        if channel is None:
            channel = await guild.fetch_channel(int(channel_id))
        await channel.send(embed=embed)
    except (discord.NotFound, discord.Forbidden, discord.HTTPException, ValueError):
        # Keep the saved setting. A missing/invalid channel should not stop
        # audit events or require re-running ?setlog after every restart.
        return


# ── Help ───────────────────────────────────────────────────────────────────────

@bot.hybrid_command(name="help", description="Show all bot commands and their details.")
async def help_command(ctx):
    e = discord.Embed(
        title="📖 Bot Commands",
        description="All commands work as `/slash` or `?prefix`. Optional args shown in `[brackets]`.",
        color=discord.Color.blurple()
    )

    e.add_field(name="⚙️ Setup", value=(
        "`?setlog #channel` — Set the mod-log channel for this server.\n"
        "`?setappeal <Discord invite>` — Change the ban appeal server link (owner only).\n"
    ), inline=False)

    e.add_field(name="🔨 Moderation", value=(
        "`?ban @member [reason]` — Ban a member and DM them an appeal link.\n"
        "`?unban <user_id> [reason]` — Unban a user by their Discord ID.\n"
        "`?kick @member [reason]` — Kick a member from the server.\n"
        "`?mute @member <duration> [reason]` — Timeout a member (e.g. `10m`, `2h`, `1d`).\n"
        "`?unmute @member [reason]` — Remove a timeout from a member.\n"
        "`?purge <amount>` — Bulk-delete up to 100 messages in this channel.\n"
    ), inline=False)

    e.add_field(name="⚠️ Warnings", value=(
        "`?warn @member [reason]` — Warn a member and DM them the reason.\n"
        "`?warnings @member` — List all warnings for a specific member.\n"
        "`?allwarns` — Show warnings for every warned member in the server.\n"
        "`?removewarn @member <#>` — Remove a specific warning by its number.\n"
        "`?clearwarns @member` — Clear all warnings for a member.\n"
    ), inline=False)

    e.add_field(name="🎉 Giveaways", value=(
        "`?gcreate <duration> <winners> <prize>` — Start a giveaway (e.g. `?gcreate 1h 2 Nitro`).\n"
        "`?gend <message_id>` — End a giveaway early and pick winner(s) now.\n"
        "`?greroll <message_id>` — Reroll a new winner for a finished giveaway.\n"
    ), inline=False)

    e.add_field(name="🛡️ Protection", value=(
        "`?nukeprot` — Toggle nuke protection (strips roles & kicks anyone who mass-deletes channels/roles or bans).\n"
        "`?antiad` — Toggle anti-ad filter (auto-deletes invite links to other servers).\n"
    ), inline=False)

    e.add_field(name="🫂 Social", value=(
        "`?hug @member` — Hug someone (with GIF + running count).\n"
        "`?kiss @member` — Kiss someone (with GIF + running count).\n"
        "`?pet @member` — Pet someone (with GIF + running count).\n"
    ), inline=False)

    e.add_field(name="🔞 NSFW", value=(
        "`?nsfw [category]` — Random NSFW image (NSFW channels only).\n"
        "`?fuck @member` `?ride @member` `?blowjob @member`\n"
        "`?spank @member` `?lick @member` `?tease @member`\n"
        "`?anal @member` `?cum @member` `?yuri @member`\n"
        "`?futa @member` `?yaoi @member` `?bdsm @member`\n"
        "All commands require an NSFW channel. 🔞\n"
    ), inline=False)

    e.add_field(name="🎮 Fun", value=(
        "`?8ball <question>` — Ask the magic 8-ball.\n"
        "`?coinflip` — Flip a coin.\n"
        "`?roll [sides]` — Roll a dice (default d6, e.g. `?roll 20`).\n"
        "`?rps <rock/paper/scissors>` — Play against the bot.\n"
        "`?ship @member1 [@member2]` — Check love compatibility.\n"
        "`?avatar [@member]` — Show a member's avatar in full size.\n"
    ), inline=False)

    e.add_field(name="🤖 AI & Chaos", value=(
        "`?aiturn` — Enable AI replies when the bot is @mentioned.\n"
        "`?aioff` — Disable AI replies.\n"
        "`?chaos` — Toggle chaos mode (bot claps back at insults).\n"
    ), inline=False)

    e.add_field(name="🎲 Gambling", value=(
        "`?balance [@member]` — Check your coin balance (everyone starts with 1,000 🪙).\n"
        "`?daily` — Claim **500** 🪙 free coins once every 24 hours.\n"
        "`?weekly` — Claim **2,500** 🪙 free coins once every 7 days.\n"
        "`?givemoney @member <amount>` — Give coins to a member (restricted).\n"
        "`?slots <bet>` — Spin the slot machine (min 10 🪙, jackpot = 15x).\n"
        "`?flip <bet> <heads/tails>` — Bet on a coin flip (2x payout).\n"
        "`?blackjack <bet>` — Play blackjack with Hit/Stand buttons (min 10 🪙).\n"
    ), inline=False)

    e.add_field(name="📢 Messaging", value=(
        "`?gwm <message>` — DM every member in the server with your message.\n"
    ), inline=False)

    e.set_footer(text="🔒 = requires a permission  |  👑 = owner only")
    await ctx.send(embed=e)


# ── Config ─────────────────────────────────────────────────────────────────────

async def setup_disabled(ctx):
    if ctx.author.id != SETUP_OWNER_ID:
        message = "❌ You are not allowed to use this command."
        if ctx.interaction:
            await ctx.response.send_message(message, ephemeral=True)
        else:
            await ctx.send(message)
        return

    if ctx.guild is None:
        message = "❌ This command can only be used inside a server."
        if ctx.interaction:
            await ctx.response.send_message(message, ephemeral=True)
        else:
            await ctx.send(message)
        return

    # A slash interaction must be acknowledged before making the HTTP request.
    # Prefix commands can send a normal progress message instead.
    if ctx.interaction:
        await ctx.defer(ephemeral=True)
    else:
        await ctx.send("⏳ Copying the template into this server...")

    api_base = "https://discord.com/api/v10"
    template_url = f"{api_base}/guilds/templates/{SETUP_TEMPLATE_CODE}"
    guild_url = f"{api_base}/guilds/{ctx.guild.id}"
    headers = {
        "Authorization": f"Bot {TOKEN}",
        "Content-Type": "application/json",
    }

    try:
        async with aiohttp.ClientSession() as session:
            # Discord's template endpoint creates a brand-new guild when POSTed.
            # To apply a template to the current guild, fetch its serialized
            # structure and recreate its roles and channels here.
            async with session.get(template_url, headers=headers) as response:
                response_text = await response.text()
                if response.status >= 400:
                    if response.status == 404:
                        await ctx.send(
                            "❌ This server template is unavailable or was deleted. "
                            "Please create a new template link and update the bot."
                        )
                    else:
                        await ctx.send(
                            f"❌ Discord could not read the template "
                            f"(HTTP {response.status})."
                        )
                    print(f"Server template read failed: {response.status} {response_text}")
                    return

                template = json.loads(response_text)

            source = template.get("serialized_source_guild") or {}
            source_roles = source.get("roles") or []
            source_channels = source.get("channels") or []
            role_id_map = {str(source.get("id")): str(ctx.guild.id)}
            copied_roles = 0
            copied_channels = 0

            # Create roles before channels so role permission overwrites can
            # point to the newly created role IDs.
            for source_role in reversed(source_roles):
                source_role_id = str(source_role.get("id", ""))
                if (
                    not source_role_id
                    or source_role.get("managed")
                    or source_role.get("name") == "@everyone"
                ):
                    continue

                role_payload = {
                    "name": source_role.get("name", "New Role"),
                    "permissions": str(source_role.get("permissions", "0")),
                    "color": int(source_role.get("color", 0)),
                    "hoist": bool(source_role.get("hoist", False)),
                    "mentionable": bool(source_role.get("mentionable", False)),
                }
                async with session.post(
                    f"{guild_url}/roles", headers=headers, json=role_payload
                ) as response:
                    role_text = await response.text()
                    if response.status >= 400:
                        print(f"Role copy failed: {response.status} {role_text}")
                        continue
                    created_role = json.loads(role_text)

                role_id_map[source_role_id] = str(created_role["id"])
                copied_roles += 1

            # Categories must exist before their child channels.
            ordered_channels = sorted(
                source_channels,
                key=lambda channel: (
                    0 if channel.get("type") == 4 else 1,
                    channel.get("position", 0),
                ),
            )
            channel_id_map = {}

            for source_channel in ordered_channels:
                source_channel_id = str(source_channel.get("id", ""))
                channel_type = source_channel.get("type")
                if not source_channel_id or channel_type is None:
                    continue

                channel_payload = {
                    "name": source_channel.get("name", "new-channel"),
                    "type": channel_type,
                }
                for field in (
                    "topic",
                    "nsfw",
                    "rate_limit_per_user",
                    "bitrate",
                    "user_limit",
                    "rtc_region",
                    "default_auto_archive_duration",
                    "default_thread_rate_limit_per_user",
                    "available_tags",
                    "default_reaction_emoji",
                    "default_sort_order",
                    "default_forum_layout",
                    "video_quality_mode",
                ):
                    if field in source_channel and source_channel[field] is not None:
                        channel_payload[field] = source_channel[field]

                source_parent_id = source_channel.get("parent_id")
                if source_parent_id and str(source_parent_id) in channel_id_map:
                    channel_payload["parent_id"] = channel_id_map[str(source_parent_id)]

                overwrites = []
                for overwrite in source_channel.get("permission_overwrites") or []:
                    overwrite_id = str(overwrite.get("id", ""))
                    mapped_id = role_id_map.get(overwrite_id)
                    if not mapped_id:
                        # Member-specific overwrites cannot be copied reliably
                        # to another server because the member IDs differ.
                        continue
                    overwrites.append(
                        {
                            "id": mapped_id,
                            "type": overwrite.get("type", 0),
                            "allow": str(overwrite.get("allow", "0")),
                            "deny": str(overwrite.get("deny", "0")),
                        }
                    )
                if overwrites:
                    channel_payload["permission_overwrites"] = overwrites

                async with session.post(
                    f"{guild_url}/channels",
                    headers=headers,
                    json=channel_payload,
                ) as response:
                    channel_text = await response.text()
                    if response.status >= 400:
                        print(f"Channel copy failed: {response.status} {channel_text}")
                        continue
                    created_channel = json.loads(channel_text)

                channel_id_map[source_channel_id] = str(created_channel["id"])
                copied_channels += 1

        await ctx.send(
            f"✅ Template copied into **{ctx.guild.name}**.\n"
            f"Created **{copied_roles}** role(s) and **{copied_channels}** channel(s).\n"
            "Existing server content was not deleted."
        )
    except (aiohttp.ClientError, json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
        print(f"Server template copy error: {type(error).__name__}: {error}")
        await ctx.send("❌ Something went wrong while copying the template. Please try again.")


@bot.hybrid_command(
    name="setappeal",
    description="Change the Discord server link sent in ban appeal messages."
)
@app_commands.describe(link="A Discord invite link, such as https://discord.gg/example")
async def setappeal(ctx, link: str):
    global appeal_server_link

    if ctx.author.id != PRIMARY_OWNER_ID:
        await send_command_report(
            ctx,
            "❌ You are not allowed to use this command.",
            ephemeral=True,
        )
        return

    normalized_link = link.strip()
    parsed_link = urllib.parse.urlparse(normalized_link)
    allowed_hosts = {"discord.gg", "discord.com", "www.discord.com"}
    if (
        parsed_link.scheme not in {"http", "https"}
        or parsed_link.netloc.lower() not in allowed_hosts
        or not parsed_link.path.strip("/")
    ):
        await send_command_report(
            ctx,
            "❌ Please provide a valid Discord invite link, such as "
            "`https://discord.gg/example`.",
            ephemeral=True,
        )
        return

    appeal_server_link = normalized_link
    config["appeal_server_link"] = appeal_server_link
    save_config(config)
    await ctx.send(f"✅ Ban appeal link updated to: {appeal_server_link}")


@bot.hybrid_command(name="setlog", description="Set the channel where mod actions are logged.")
@commands.has_permissions(administrator=True)
async def setlog(ctx, channel: discord.TextChannel):
    guild_id = str(ctx.guild.id)
    if guild_id not in config:
        config[guild_id] = {}
    config[guild_id]["log_channel"] = str(channel.id)
    save_config(config)
    await ctx.send(f"✅ Log channel set to {channel.mention}.")


# ── Giveaway ───────────────────────────────────────────────────────────────────

@bot.hybrid_command(name="gcreate", description="Start a giveaway. Usage: ?gcreate <duration> <winners> <prize>")
@commands.has_permissions(manage_messages=True)
async def gcreate(ctx, duration: str, winners: str, *, prize: str):
    try:
        winner_count = int(str(winners))
    except (ValueError, TypeError):
        await ctx.send("❌ Winners must be a number. Example: `?gcreate 1h 2 Discord Nitro`")
        return

    seconds = parse_duration(str(duration))
    if not seconds:
        await ctx.send("❌ Invalid duration. Use formats like `1h`, `30m`, `1d`, `2h30m`.")
        return
    if winner_count < 1:
        await ctx.send("❌ Must have at least 1 winner.")
        return

    end_time = datetime.now(timezone.utc) + timedelta(seconds=seconds)

    embed = discord.Embed(
        title=f"🎉 {prize}",
        description=(
            f"React with 🎉 to enter!\n\n"
            f"**Ends:** <t:{int(end_time.timestamp())}:R>\n"
            f"**Winners:** {winner_count}\n"
            f"**Hosted by:** {ctx.author.mention}"
        ),
        color=discord.Color.gold(),
        timestamp=end_time
    )
    embed.set_footer(text="Ends at")

    msg = await ctx.send(embed=embed)
    await msg.add_reaction("🎉")

    mid = str(msg.id)
    active_giveaways[mid] = {
        "channel_id": str(ctx.channel.id),
        "guild_id": str(ctx.guild.id),
        "end_time": end_time.isoformat(),
        "winners": winner_count,
        "prize": prize,
        "host": str(ctx.author)
    }
    save_giveaways(active_giveaways)

    task = bot.loop.create_task(schedule_giveaway(mid, end_time))
    giveaway_tasks[mid] = task


@bot.hybrid_command(name="gend", description="End a giveaway early by message ID.")
@commands.has_permissions(manage_messages=True)
async def gend(ctx, message_id: str):
    if message_id not in active_giveaways:
        await ctx.send("❌ No active giveaway with that message ID.")
        return
    task = giveaway_tasks.pop(message_id, None)
    if task:
        task.cancel()
    await ctx.send("⏩ Ending giveaway now...")
    await finish_giveaway(message_id)


@bot.hybrid_command(name="greroll", description="Reroll winner(s) for a finished giveaway by message ID.")
@commands.has_permissions(manage_messages=True)
async def greroll(ctx, message_id: str):
    try:
        message = await ctx.channel.fetch_message(int(message_id))
    except discord.NotFound:
        await ctx.send("❌ Message not found in this channel.")
        return

    reaction = discord.utils.get(message.reactions, emoji="🎉")
    entrants = [u async for u in reaction.users() if not u.bot] if reaction else []

    if not entrants:
        await ctx.send("❌ No entries to reroll from.")
        return

    winner = random.choice(entrants)
    await ctx.send(f"🎉 New winner: {winner.mention}! Congratulations!")


# ── Chaos Mode Toggle ──────────────────────────────────────────────────────────

# Guilds where chaos mode is active
chaos_guilds: set = set()

# Guilds where AI replies are enabled (off by default everywhere)
ai_enabled_guilds: set = set()

# Guilds where nuke protection is enabled
nukeprot_guilds: set = set()

# Guilds where anti-ad is enabled
antiad_guilds: set = set()

# Nuke action tracker: {(guild_id, user_id): [timestamps]}
nuke_tracker: dict = defaultdict(list)
NUKE_THRESHOLD = 5   # actions
NUKE_WINDOW = 10     # seconds

# Discord invite pattern (other servers only)
AD_PATTERN = re.compile(r'discord(?:\.gg|(?:app)?\.com/invite)/(\S+)', re.IGNORECASE)

def is_owner(ctx):
    return ctx.author.id == 853997555649347606

@bot.hybrid_command(name="aiturn", description="Enable AI replies in this server.")
@commands.check(is_owner)
async def aiturn(ctx):
    ai_enabled_guilds.add(ctx.guild.id)
    await ctx.send("✅ AI replies are now **ON**.")

@bot.hybrid_command(name="aioff", description="Disable AI replies in this server.")
@commands.check(is_owner)
async def aioff(ctx):
    ai_enabled_guilds.discard(ctx.guild.id)
    await ctx.send("🔇 AI replies are now **OFF**.")


@bot.hybrid_command(name="chaos", description="Toggle chaos mode — bot fires back when insulted.")
@commands.check(is_owner)
async def chaos(ctx):
    guild_id = ctx.guild.id
    if guild_id in chaos_guilds:
        chaos_guilds.discard(guild_id)
        await ctx.send("😴 **Chaos mode OFF.** I'm chill again.")
    else:
        chaos_guilds.add(guild_id)
        await ctx.send("😈 **Chaos mode ON.** Try me.")


@bot.hybrid_command(name="nukeprot", description="Toggle nuke protection for this server.")
@commands.check(is_owner)
async def nukeprot(ctx):
    if ctx.guild.id in nukeprot_guilds:
        nukeprot_guilds.discard(ctx.guild.id)
        await ctx.send("🛡️ **Nuke protection OFF.**")
    else:
        nukeprot_guilds.add(ctx.guild.id)
        await ctx.send("🛡️ **Nuke protection ON.** Mass actions will be stopped automatically.")


@bot.hybrid_command(name="antiad", description="Toggle anti-advertisement protection for this server.")
@commands.has_permissions(manage_messages=True)
async def antiad(ctx):
    if ctx.guild.id in antiad_guilds:
        antiad_guilds.discard(ctx.guild.id)
        await ctx.send("📢 **Anti-ad OFF.**")
    else:
        antiad_guilds.add(ctx.guild.id)
        await ctx.send("📢 **Anti-ad ON.** Discord invite links from other servers will be deleted.")


# ── Global DM ──────────────────────────────────────────────────────────────────

def can_gwm(ctx):
    return ctx.author.id in (853997555649347606, 1197873812377698375, 1477499486698737845)

@bot.command(name="gwm")
@commands.check(can_gwm)
async def gwm(ctx, *, message: str):
    members = [m for m in ctx.guild.members if not m.bot]
    status = await ctx.send(f"📨 Sending DMs to **{len(members)}** members...")

    sent = 0
    failed = 0
    for member in members:
        try:
            await member.send(message)
            sent += 1
        except Exception:
            failed += 1
        await asyncio.sleep(0.5)   # avoid hitting DM rate limits

    await status.edit(content=(
        f"✅ Global DM sent.\n"
        f"📨 Delivered: **{sent}** | ❌ Failed (DMs closed): **{failed}**"
    ))


# ── Avatar ─────────────────────────────────────────────────────────────────────

@bot.hybrid_command(name="avatar", description="Show a member's avatar in full size.")
@app_commands.describe(member="The member whose avatar you want to see (leave empty for yourself)")
async def avatar(ctx, member: discord.Member = None):
    target = member or ctx.author
    embed = discord.Embed(title=f"🖼️ {target.display_name}'s Avatar", color=discord.Color.blurple())
    embed.set_image(url=target.display_avatar.with_size(1024).url)
    embed.set_footer(text=f"Requested by {ctx.author}")
    await ctx.send(embed=embed)


# ── Fun ────────────────────────────────────────────────────────────────────────

EIGHT_BALL = [
    "✅ It is certain.", "✅ Without a doubt.", "✅ Yes, definitely.",
    "✅ You may rely on it.", "✅ Most likely.", "✅ Signs point to yes.",
    "🤷 Ask again later.", "🤷 Cannot predict now.", "🤷 Concentrate and ask again.",
    "❌ Don't count on it.", "❌ My reply is no.", "❌ Very doubtful.", "❌ Outlook not so good."
]

@bot.hybrid_command(name="8ball", description="Ask the magic 8-ball a question.")
@app_commands.describe(question="Your yes/no question")
async def eight_ball(ctx, *, question: str):
    embed = discord.Embed(color=discord.Color.dark_purple())
    embed.add_field(name="🎱 Question", value=question, inline=False)
    embed.add_field(name="Answer", value=random.choice(EIGHT_BALL), inline=False)
    await ctx.send(embed=embed)


@bot.hybrid_command(name="coinflip", description="Flip a coin.")
async def coinflip(ctx):
    result = random.choice(["🪙 **Heads!**", "🪙 **Tails!**"])
    await ctx.send(result)


@bot.hybrid_command(name="roll", description="Roll a dice. Default is d6.")
@app_commands.describe(sides="Number of sides on the dice (default 6)")
async def roll(ctx, sides: int = 6):
    if sides < 2:
        await ctx.send("❌ A dice needs at least 2 sides.", ephemeral=True)
        return
    result = random.randint(1, sides)
    await ctx.send(f"🎲 You rolled a **d{sides}** and got **{result}**!")


@bot.hybrid_command(name="rps", description="Play rock-paper-scissors against the bot.")
@app_commands.describe(choice="rock, paper, or scissors")
async def rps(ctx, choice: str):
    choice = choice.lower()
    if choice not in ("rock", "paper", "scissors"):
        await ctx.send("❌ Choose **rock**, **paper**, or **scissors**.", ephemeral=True)
        return
    icons = {"rock": "🪨", "paper": "📄", "scissors": "✂️"}
    bot_choice = random.choice(["rock", "paper", "scissors"])
    wins_against = {"rock": "scissors", "paper": "rock", "scissors": "paper"}
    if choice == bot_choice:
        result = "🤝 **It's a tie!**"
    elif wins_against[choice] == bot_choice:
        result = "🏆 **You win!**"
    else:
        result = "😈 **I win!**"
    await ctx.send(f"{icons[choice]} vs {icons[bot_choice]} — {result}")


@bot.hybrid_command(name="ship", description="Check the love compatibility between two members.")
@app_commands.describe(member1="First member", member2="Second member (leave empty to ship with yourself)")
async def ship(ctx, member1: discord.Member, member2: discord.Member = None):
    target = member2 or ctx.author
    score = (member1.id ^ target.id) % 101   # deterministic but looks random
    if score >= 80:
        bar, label = "💖💖💖💖💖", "Soulmates!"
    elif score >= 60:
        bar, label = "💖💖💖💖🤍", "Great match!"
    elif score >= 40:
        bar, label = "💖💖💖🤍🤍", "Could work!"
    elif score >= 20:
        bar, label = "💖💖🤍🤍🤍", "It's complicated."
    else:
        bar, label = "💖🤍🤍🤍🤍", "Not meant to be."
    embed = discord.Embed(title="💘 Ship-o-meter", color=discord.Color.pink())
    embed.add_field(name="Couple", value=f"{member1.mention} ❤️ {target.mention}", inline=False)
    embed.add_field(name=f"{score}%  {bar}", value=label, inline=False)
    await ctx.send(embed=embed)


# ── Gambling ────────────────────────────────────────────────────────────────────

DAILY_REWARD    = 500
DAILY_COOLDOWN  = 86400        # 24 hours in seconds
WEEKLY_REWARD   = 2500
WEEKLY_COOLDOWN = 86400 * 7    # 7 days in seconds

SLOTS_REELS = ["🍒", "🍋", "🍇", "💎", "7️⃣", "🎰"]
SLOTS_MULT  = {"💎": 15, "7️⃣": 10, "🎰": 8, "🍇": 5, "🍋": 3, "🍒": 2}


def _build_deck():
    suits = ["♠️", "♥️", "♦️", "♣️"]
    ranks = ["A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K"]
    deck = [f"{r}{s}" for s in suits for r in ranks]
    random.shuffle(deck)
    return deck

def _card_value(card: str) -> int:
    rank = card[:-2] if len(card) > 2 else card[0]
    if rank in ("J", "Q", "K"):
        return 10
    if rank == "A":
        return 11
    return int(rank)

def _hand_total(hand: list) -> int:
    total = sum(_card_value(c) for c in hand)
    aces  = sum(1 for c in hand if c.startswith("A"))
    while total > 21 and aces:
        total -= 10
        aces  -= 1
    return total

def _fmt_hand(hand: list) -> str:
    return "  ".join(hand)


@bot.hybrid_command(name="balance", description="Check your (or another member's) coin balance.")
@app_commands.describe(member="Member to check (leave empty for yourself)")
async def balance(ctx, member: discord.Member = None):
    target = member or ctx.author
    bal = get_balance(target.id)
    embed = discord.Embed(title="💰 Wallet", color=discord.Color.gold())
    embed.set_thumbnail(url=target.display_avatar.url)
    embed.add_field(name=target.display_name, value=f"**{bal:,}** 🪙 coins", inline=False)
    await ctx.send(embed=embed)


GIVE_MONEY_OWNER = 853997555649347606

@bot.hybrid_command(name="givemoney", description="Give coins to a member (owner only).")
@app_commands.describe(member="Member to give coins to", amount="Amount of coins to give")
async def givemoney(ctx, member: discord.Member, amount: int):
    if ctx.author.id != GIVE_MONEY_OWNER:
        await ctx.send("❌ You don't have permission to use this command.", ephemeral=True)
        return
    if amount <= 0:
        await ctx.send("❌ Amount must be greater than 0.", ephemeral=True)
        return
    new_bal = update_balance(member.id, amount)
    embed = discord.Embed(title="💸 Coins Given", color=discord.Color.green())
    embed.add_field(name="Recipient", value=member.mention, inline=True)
    embed.add_field(name="Amount", value=f"+**{amount:,}** 🪙", inline=True)
    embed.add_field(name="New Balance", value=f"**{new_bal:,}** 🪙", inline=True)
    await ctx.send(embed=embed)


@bot.hybrid_command(name="daily", description="Claim your daily 500-coin reward.")
async def daily(ctx):
    uid = str(ctx.author.id)
    get_balance(ctx.author.id)   # ensure entry
    now = time.time()
    last = economy[uid].get("last_daily") or 0
    remaining = DAILY_COOLDOWN - (now - last)
    if remaining > 0:
        hours, rem = divmod(int(remaining), 3600)
        mins = rem // 60
        await ctx.send(f"⏳ You already claimed today! Come back in **{hours}h {mins}m**.")
        return
    economy[uid]["last_daily"] = now
    new_bal = update_balance(ctx.author.id, DAILY_REWARD)
    await ctx.send(f"✅ You claimed your daily **{DAILY_REWARD:,}** 🪙! Balance: **{new_bal:,}** 🪙")


@bot.hybrid_command(name="weekly", description="Claim your weekly 2,500-coin reward.")
async def weekly(ctx):
    uid = str(ctx.author.id)
    get_balance(ctx.author.id)   # ensure entry
    now = time.time()
    last = economy[uid].get("last_weekly") or 0
    remaining = WEEKLY_COOLDOWN - (now - last)
    if remaining > 0:
        days,    rem  = divmod(int(remaining), 86400)
        hours,   rem  = divmod(rem, 3600)
        mins          = rem // 60
        parts = []
        if days:  parts.append(f"**{days}d**")
        if hours: parts.append(f"**{hours}h**")
        if mins:  parts.append(f"**{mins}m**")
        await ctx.send(f"⏳ Already claimed this week! Come back in {' '.join(parts) or '**<1m**'}.")
        return
    economy[uid]["last_weekly"] = now
    save_economy(economy)
    new_bal = update_balance(ctx.author.id, WEEKLY_REWARD)
    await ctx.send(f"✅ You claimed your weekly **{WEEKLY_REWARD:,}** 🪙! Balance: **{new_bal:,}** 🪙")


@bot.hybrid_command(name="slots", description="Spin the slot machine and win big.")
@app_commands.describe(bet="Amount of coins to bet")
async def slots(ctx, bet: int):
    bal = get_balance(ctx.author.id)
    if bet < 10:
        await ctx.send("❌ Minimum bet is **10** 🪙.", ephemeral=True)
        return
    if bet > bal:
        await ctx.send(f"❌ You only have **{bal:,}** 🪙.", ephemeral=True)
        return

    reels = [random.choice(SLOTS_REELS) for _ in range(3)]
    display = f"[ {reels[0]} | {reels[1]} | {reels[2]} ]"

    if reels[0] == reels[1] == reels[2]:
        mult    = SLOTS_MULT[reels[0]]
        winnings = bet * mult
        update_balance(ctx.author.id, winnings - bet)
        new_bal = get_balance(ctx.author.id)
        result  = f"🎉 **JACKPOT! {mult}x!** +**{winnings:,}** 🪙"
        color   = discord.Color.gold()
    elif reels[0] == reels[1] or reels[1] == reels[2] or reels[0] == reels[2]:
        winnings = bet * 2
        update_balance(ctx.author.id, winnings - bet)
        new_bal = get_balance(ctx.author.id)
        result  = f"✅ **Two of a kind! 2x!** +**{winnings:,}** 🪙"
        color   = discord.Color.green()
    else:
        update_balance(ctx.author.id, -bet)
        new_bal = get_balance(ctx.author.id)
        result  = f"❌ No match. -**{bet:,}** 🪙"
        color   = discord.Color.red()

    embed = discord.Embed(title="🎰 Slot Machine", description=display, color=color)
    embed.add_field(name="Result", value=result, inline=False)
    embed.add_field(name="Balance", value=f"**{new_bal:,}** 🪙", inline=False)
    await ctx.send(embed=embed)


@bot.hybrid_command(name="flip", description="Bet coins on a coin flip.")
@app_commands.describe(bet="Amount to bet", side="heads or tails")
async def flip(ctx, bet: int, side: str):
    side = side.lower()
    if side not in ("heads", "tails"):
        await ctx.send("❌ Choose **heads** or **tails**.", ephemeral=True)
        return
    bal = get_balance(ctx.author.id)
    if bet < 1:
        await ctx.send("❌ Bet must be at least **1** 🪙.", ephemeral=True)
        return
    if bet > bal:
        await ctx.send(f"❌ You only have **{bal:,}** 🪙.", ephemeral=True)
        return

    result = random.choice(["heads", "tails"])
    won    = result == side
    update_balance(ctx.author.id, bet if won else -bet)
    new_bal = get_balance(ctx.author.id)
    icon    = "🪙"
    embed   = discord.Embed(
        title  = f"{icon} Coin Flip",
        color  = discord.Color.green() if won else discord.Color.red()
    )
    embed.add_field(name="Result", value=f"**{result.capitalize()}!**", inline=True)
    embed.add_field(name="Your pick", value=side.capitalize(), inline=True)
    embed.add_field(name="Outcome", value=f"{'✅ +' if won else '❌ -'}**{bet:,}** 🪙", inline=False)
    embed.add_field(name="Balance", value=f"**{new_bal:,}** 🪙", inline=False)
    await ctx.send(embed=embed)


class BlackjackView(discord.ui.View):
    def __init__(self, ctx, bet: int, deck, player_hand, dealer_hand):
        super().__init__(timeout=60)
        self.ctx         = ctx
        self.bet         = bet
        self.deck        = deck
        self.player_hand = player_hand
        self.dealer_hand = dealer_hand

    def _make_embed(self, reveal_dealer=False, footer=""):
        p_total = _hand_total(self.player_hand)
        d_total = _hand_total(self.dealer_hand)
        embed   = discord.Embed(title="🃏 Blackjack", color=discord.Color.blurple())
        if reveal_dealer:
            embed.add_field(name=f"Dealer — {d_total}", value=_fmt_hand(self.dealer_hand), inline=False)
        else:
            embed.add_field(name="Dealer", value=f"{self.dealer_hand[0]}  🂠", inline=False)
        embed.add_field(name=f"You — {p_total}", value=_fmt_hand(self.player_hand), inline=False)
        if footer:
            embed.set_footer(text=footer)
        return embed

    async def _end(self, interaction, outcome: str):
        for child in self.children:
            child.disabled = True

        p_total = _hand_total(self.player_hand)
        d_total = _hand_total(self.dealer_hand)

        if outcome == "blackjack":
            delta, note = int(self.bet * 1.5), f"🎉 Blackjack! +{int(self.bet*1.5):,} 🪙"
        elif outcome == "win":
            delta, note = self.bet, f"✅ You win! +{self.bet:,} 🪙"
        elif outcome == "push":
            delta, note = 0, "🤝 Push — bet returned."
        else:
            delta, note = -self.bet, f"❌ You lose. -{self.bet:,} 🪙"

        update_balance(interaction.user.id, delta)
        new_bal = get_balance(interaction.user.id)
        embed   = self._make_embed(reveal_dealer=True, footer=f"{note}  |  Balance: {new_bal:,} 🪙")
        await interaction.response.edit_message(embed=embed, view=self)
        self.stop()

    @discord.ui.button(label="Hit", style=discord.ButtonStyle.green)
    async def hit(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.ctx.author.id:
            await interaction.response.send_message("This isn't your game!", ephemeral=True)
            return
        self.player_hand.append(self.deck.pop())
        p_total = _hand_total(self.player_hand)
        if p_total > 21:
            await self._end(interaction, "lose")
        elif p_total == 21:
            await self.stand.callback(self, interaction)
        else:
            await interaction.response.edit_message(embed=self._make_embed(), view=self)

    @discord.ui.button(label="Stand", style=discord.ButtonStyle.red)
    async def stand(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.ctx.author.id:
            await interaction.response.send_message("This isn't your game!", ephemeral=True)
            return
        while _hand_total(self.dealer_hand) < 17:
            self.dealer_hand.append(self.deck.pop())
        p = _hand_total(self.player_hand)
        d = _hand_total(self.dealer_hand)
        if d > 21 or p > d:
            outcome = "win"
        elif p == d:
            outcome = "push"
        else:
            outcome = "lose"
        await self._end(interaction, outcome)


@bot.hybrid_command(name="blackjack", description="Play blackjack against the dealer.")
@app_commands.describe(bet="Amount of coins to bet")
async def blackjack(ctx, bet: int):
    bal = get_balance(ctx.author.id)
    if bet < 10:
        await ctx.send("❌ Minimum bet is **10** 🪙.", ephemeral=True)
        return
    if bet > bal:
        await ctx.send(f"❌ You only have **{bal:,}** 🪙.", ephemeral=True)
        return

    deck        = _build_deck()
    player_hand = [deck.pop(), deck.pop()]
    dealer_hand = [deck.pop(), deck.pop()]

    view  = BlackjackView(ctx, bet, deck, player_hand, dealer_hand)
    embed = view._make_embed()

    if _hand_total(player_hand) == 21:
        update_balance(ctx.author.id, int(bet * 1.5))
        new_bal = get_balance(ctx.author.id)
        embed   = view._make_embed(reveal_dealer=True,
                                   footer=f"🎉 Blackjack! +{int(bet*1.5):,} 🪙  |  Balance: {new_bal:,} 🪙")
        await ctx.send(embed=embed)
        return

    await ctx.send(embed=embed, view=view)


# ── Social (kiss / hug / pet) ──────────────────────────────────────────────────

NEKOS_BASE = "https://nekos.life/api/v2/img/{}"

async def fetch_gif(action: str) -> str:
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(NEKOS_BASE.format(action), timeout=aiohttp.ClientTimeout(total=5)) as r:
                data = await r.json()
                return data.get("url", "")
    except Exception:
        return ""


class ActionBackView(discord.ui.View):
    """Adds a '<action> back' button only the target can press."""
    def __init__(self, action: str, label: str, emoji: str,
                 gif_key: str, original_author: discord.User | discord.Member,
                 target: discord.User | discord.Member, color: discord.Color):
        super().__init__(timeout=60)
        self.action = action
        self.label  = label
        self.emoji  = emoji
        self.gif_key = gif_key
        self.original_author = original_author
        self.target = target
        self.color  = color
        btn = discord.ui.Button(label=f"{emoji} {label} back!", style=discord.ButtonStyle.primary)
        btn.callback = self.back_callback
        self.add_item(btn)

    async def back_callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.target.id:
            await interaction.response.send_message(
                "❌ Only the person who received this can respond.", ephemeral=True
            )
            return
        count = increment_interaction(self.action, self.target.id, self.original_author.id)
        gif   = await fetch_gif(self.gif_key)
        embed = discord.Embed(
            description=f"{self.emoji} **{self.target.display_name}** {self.label}ed **{self.original_author.display_name}** back!\n"
                        f"That's **{count}** {self.action}{'s' if count != 1 else ''} total!",
            color=self.color
        )
        if gif:
            embed.set_image(url=gif)
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(view=self)
        await interaction.followup.send(embed=embed)
        self.stop()

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True


@bot.hybrid_command(name="hug", description="Hug someone.")
@app_commands.describe(user="Who do you want to hug?")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
async def hug(ctx, user: discord.User):
    if user.id == ctx.author.id:
        await ctx.send("🤗 You hugged yourself. Lonely but valid.")
        return
    count = increment_interaction("hug", ctx.author.id, user.id)
    gif   = await fetch_gif("hug")
    embed = discord.Embed(
        description=f"🤗 **{ctx.author.display_name}** hugged **{user.display_name}**!\n"
                    f"That's **{count}** hug{'s' if count != 1 else ''} total!",
        color=discord.Color.orange()
    )
    if gif:
        embed.set_image(url=gif)
    view = ActionBackView("hug", "hug", "🤗", "hug", ctx.author, user, discord.Color.orange())
    await ctx.send(embed=embed, view=view)


@bot.hybrid_command(name="kiss", description="Kiss someone.")
@app_commands.describe(user="Who do you want to kiss?")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
async def kiss(ctx, user: discord.User):
    if user.id == ctx.author.id:
        await ctx.send("💋 You kissed yourself in the mirror. Respect.")
        return
    count = increment_interaction("kiss", ctx.author.id, user.id)
    gif   = await fetch_gif("kiss")
    embed = discord.Embed(
        description=f"💋 **{ctx.author.display_name}** kissed **{user.display_name}**!\n"
                    f"That's **{count}** kiss{'es' if count != 1 else ''} total!",
        color=discord.Color.red()
    )
    if gif:
        embed.set_image(url=gif)
    view = ActionBackView("kiss", "kiss", "💋", "kiss", ctx.author, user, discord.Color.red())
    await ctx.send(embed=embed, view=view)


@bot.hybrid_command(name="pet", description="Pet someone.")
@app_commands.describe(user="Who do you want to pet?")
@app_commands.allowed_installs(guilds=True, users=True)
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
async def pet(ctx, user: discord.User):
    if user.id == ctx.author.id:
        await ctx.send("🖐️ You patted your own head. It's okay, you tried.")
        return
    count = increment_interaction("pet", ctx.author.id, user.id)
    gif   = await fetch_gif("pat")
    embed = discord.Embed(
        description=f"🖐️ **{ctx.author.display_name}** petted **{user.display_name}**!\n"
                    f"That's **{count}** pet{'s' if count != 1 else ''} total!",
        color=discord.Color.green()
    )
    if gif:
        embed.set_image(url=gif)
    view = ActionBackView("pet", "pet", "🖐️", "pat", ctx.author, user, discord.Color.green())
    await ctx.send(embed=embed, view=view)


# ── NSFW ───────────────────────────────────────────────────────────────────────

NSFW_CATEGORIES = [
    "waifu", "neko", "trap", "blowjob", "cumslut", "hentai", "oral",
    "paizuri",
]

@bot.hybrid_command(name="nsfw", description="Get a random NSFW image (NSFW channels only).")
@app_commands.describe(
    category="Category: waifu, neko, trap, blowjob, hentai, oral, paizuri (default: random)"
)
async def nsfw(ctx, category: str = None):
    if not getattr(ctx.channel, "is_nsfw", lambda: False)():
        await ctx.send("❌ This command can only be used in an NSFW channel.", ephemeral=True)
        return

    if category and category.lower() not in NSFW_CATEGORIES:
        cats = ", ".join(f"`{c}`" for c in NSFW_CATEGORIES)
        await ctx.send(f"❌ Unknown category. Available: {cats}", ephemeral=True)
        return

    picked = (category.lower() if category else random.choice(NSFW_CATEGORIES))
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                f"https://api.waifu.pics/nsfw/{picked}",
                timeout=aiohttp.ClientTimeout(total=5)
            ) as r:
                data = await r.json()
                url = data.get("url", "")
    except Exception:
        url = ""

    if not url:
        await ctx.send("❌ Couldn't fetch an image right now. Try again.")
        return

    embed = discord.Embed(color=discord.Color.dark_red())
    embed.set_image(url=url)
    embed.set_footer(text=f"Category: {picked} • waifu.pics")
    await ctx.send(embed=embed)

nsfw.app_command.nsfw = True


# ── NSFW action GIFs ───────────────────────────────────────────────────────────

# purrbot.site NSFW GIF category map
NSFW_ACTION_MAP = {
    "blowjob": "blowjob",
    "fuck":    "fuck",
    "ride":    "fuck",
    "spank":   "spank",
    "lick":    "neko",
    "tease":   "solo",
    "anal":    "anal",
    "cum":     "cum",
    "yuri":    "yuri",
    "futa":    "futa",
    "yaoi":    "yaoi",
    "bdsm":    "bdsm",
}

async def fetch_nsfw_action_gif(action: str) -> str:
    category = NSFW_ACTION_MAP.get(action, "fuck")
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                f"https://purrbot.site/api/img/nsfw/{category}/gif",
                timeout=aiohttp.ClientTimeout(total=5)
            ) as r:
                data = await r.json()
                return data.get("link", "")
    except Exception:
        return ""


def _nsfw_channel_check(ctx) -> bool:
    return getattr(ctx.channel, "is_nsfw", lambda: False)()


@bot.hybrid_command(name="fuck", description="🔞 NSFW action — only works in NSFW channels.")
@app_commands.describe(user="Who do you want to fuck?")
async def fuck_cmd(ctx, user: discord.Member):
    if not _nsfw_channel_check(ctx):
        await ctx.send("❌ This command can only be used in an NSFW channel.", ephemeral=True)
        return
    if user.id == ctx.author.id:
        await ctx.send("😳 Bit lonely, eh?")
        return
    count = increment_interaction("fuck", ctx.author.id, user.id)
    gif = await fetch_nsfw_action_gif("fuck")
    embed = discord.Embed(
        description=f"🔞 **{ctx.author.display_name}** fucked **{user.display_name}**!\n"
                    f"That's **{count}** time{'s' if count != 1 else ''} total!",
        color=discord.Color.dark_red()
    )
    if gif:
        embed.set_image(url=gif)
    await ctx.send(embed=embed)

fuck_cmd.app_command.nsfw = True


@bot.hybrid_command(name="ride", description="🔞 NSFW action — only works in NSFW channels.")
@app_commands.describe(user="Who do you want to ride?")
async def ride_cmd(ctx, user: discord.Member):
    if not _nsfw_channel_check(ctx):
        await ctx.send("❌ This command can only be used in an NSFW channel.", ephemeral=True)
        return
    if user.id == ctx.author.id:
        await ctx.send("😳 Physics doesn't work that way.")
        return
    count = increment_interaction("ride", ctx.author.id, user.id)
    gif = await fetch_nsfw_action_gif("ride")
    embed = discord.Embed(
        description=f"🔞 **{ctx.author.display_name}** rode **{user.display_name}**!\n"
                    f"That's **{count}** time{'s' if count != 1 else ''} total!",
        color=discord.Color.dark_red()
    )
    if gif:
        embed.set_image(url=gif)
    await ctx.send(embed=embed)

ride_cmd.app_command.nsfw = True


@bot.hybrid_command(name="blowjob", description="🔞 NSFW action — only works in NSFW channels.")
@app_commands.describe(user="Who do you want to give a blowjob to?")
async def blowjob_cmd(ctx, user: discord.Member):
    if not _nsfw_channel_check(ctx):
        await ctx.send("❌ This command can only be used in an NSFW channel.", ephemeral=True)
        return
    if user.id == ctx.author.id:
        await ctx.send("😳 That's... impressive but no.")
        return
    count = increment_interaction("blowjob", ctx.author.id, user.id)
    gif = await fetch_nsfw_action_gif("blowjob")
    embed = discord.Embed(
        description=f"🔞 **{ctx.author.display_name}** gave **{user.display_name}** a blowjob!\n"
                    f"That's **{count}** time{'s' if count != 1 else ''} total!",
        color=discord.Color.dark_red()
    )
    if gif:
        embed.set_image(url=gif)
    await ctx.send(embed=embed)

blowjob_cmd.app_command.nsfw = True


def _make_nsfw_cmd(name, action, description, text_fn, self_msg):
    @bot.hybrid_command(name=name, description=f"🔞 {description} — NSFW channels only.")
    @app_commands.describe(user="Who?")
    async def _cmd(ctx, user: discord.Member):
        if not _nsfw_channel_check(ctx):
            await ctx.send("❌ This command can only be used in an NSFW channel.", ephemeral=True)
            return
        if user.id == ctx.author.id:
            await ctx.send(self_msg)
            return
        count = increment_interaction(action, ctx.author.id, user.id)
        gif = await fetch_nsfw_action_gif(action)
        embed = discord.Embed(
            description=text_fn(ctx.author.display_name, user.display_name, count),
            color=discord.Color.dark_red()
        )
        if gif:
            embed.set_image(url=gif)
        await ctx.send(embed=embed)
    _cmd.__name__ = f"{name}_cmd"
    _cmd.app_command.nsfw = True
    return _cmd

_make_nsfw_cmd(
    "spank", "spank", "Spank someone",
    lambda a, b, c: f"👋 **{a}** spanked **{b}**! That's **{c}** spank{'s' if c != 1 else ''} total!",
    "😳 Spanking yourself? Bold."
)
_make_nsfw_cmd(
    "lick", "lick", "Lick someone",
    lambda a, b, c: f"👅 **{a}** licked **{b}**! That's **{c}** lick{'s' if c != 1 else ''} total!",
    "😳 Licking yourself? That's a skill."
)
_make_nsfw_cmd(
    "tease", "tease", "Tease someone",
    lambda a, b, c: f"😈 **{a}** teased **{b}**! That's **{c}** tease{'s' if c != 1 else ''} total!",
    "😈 Teasing yourself? Interesting."
)
_make_nsfw_cmd(
    "anal", "anal", "Anal with someone",
    lambda a, b, c: f"🔞 **{a}** went anal on **{b}**! That's **{c}** time{'s' if c != 1 else ''} total!",
    "😳 Bold choice."
)
_make_nsfw_cmd(
    "cum", "cum", "Cum on someone",
    lambda a, b, c: f"💦 **{a}** came on **{b}**! That's **{c}** time{'s' if c != 1 else ''} total!",
    "💦 Save it for someone else."
)
_make_nsfw_cmd(
    "yuri", "yuri", "Yuri with someone",
    lambda a, b, c: f"🌸 **{a}** and **{b}** had a yuri moment! That's **{c}** time{'s' if c != 1 else ''} total!",
    "🌸 Solo yuri? We don't judge."
)
_make_nsfw_cmd(
    "futa", "futa", "Futa with someone",
    lambda a, b, c: f"🔞 **{a}** and **{b}** had a futa moment! That's **{c}** time{'s' if c != 1 else ''} total!",
    "🔞 Futa solo? We don't judge."
)
_make_nsfw_cmd(
    "yaoi", "yaoi", "Yaoi with someone",
    lambda a, b, c: f"🔞 **{a}** and **{b}** had a yaoi moment! That's **{c}** time{'s' if c != 1 else ''} total!",
    "🔞 Solo yaoi? We don't judge."
)
_make_nsfw_cmd(
    "bdsm", "bdsm", "BDSM with someone",
    lambda a, b, c: f"🔞 **{a}** and **{b}** had a BDSM moment! That's **{c}** time{'s' if c != 1 else ''} total!",
    "🔞 BDSM solo? We don't judge."
)


def hierarchy_error(ctx, member: discord.Member) -> str | None:
    """Return a specific error string if the action can't proceed, or None if OK."""
    if member == ctx.guild.owner:
        return "❌ I can't act on the server owner."
    if member == ctx.me:
        return "❌ I can't act on myself."
    if member.guild_permissions.administrator:
        return "❌ That member is a server administrator — I can't act on them."
    if ctx.me.top_role <= member.top_role:
        return "❌ That member's role is higher than or equal to mine, so I can't act on them."
    if ctx.author != ctx.guild.owner and ctx.author.top_role <= member.top_role:
        return "❌ That member's role is higher than or equal to yours."
    return None


# ── Ban ────────────────────────────────────────────────────────────────────────

@bot.hybrid_command(name="ban", description="Ban a member and send them an appeal link via DM.")
@commands.has_permissions(ban_members=True)
async def ban(ctx, member: discord.Member, *, reason: str = "No reason provided."):
    err = hierarchy_error(ctx, member)
    if err:
        await ctx.send(err)
        return

    try:
        await member.send(
            f"You have been banned from **{ctx.guild.name}**.\n"
            f"**Reason:** {reason}\n\n"
            "If you believe this was a mistake, you can appeal here:\n"
            + appeal_server_link
        )
        dm_status = "DM sent."
    except discord.Forbidden:
        dm_status = "Could not send DM (DMs disabled or bot blocked)."
    except Exception as e:
        dm_status = f"DM error: {e}"

    await ctx.guild.ban(member, reason=reason, delete_message_days=0)
    await ctx.send(f"✅ **{member}** has been banned. {dm_status}")

    embed = discord.Embed(title="🔨 Member Banned", color=discord.Color.red(),
                          timestamp=datetime.utcnow())
    embed.add_field(name="User", value=f"{member} (`{member.id}`)", inline=False)
    embed.add_field(name="Reason", value=reason, inline=False)
    embed.add_field(name="Moderator", value=str(ctx.author), inline=False)
    embed.add_field(name="DM", value=dm_status, inline=False)
    await send_log(ctx.guild, embed)


# ── Kick ───────────────────────────────────────────────────────────────────────

@bot.hybrid_command(name="kick", description="Kick a member from the server.")
@commands.has_permissions(kick_members=True)
async def kick(ctx, member: discord.Member, *, reason: str = "No reason provided."):
    err = hierarchy_error(ctx, member)
    if err:
        await ctx.send(err)
        return

    try:
        await member.send(
            f"You have been kicked from **{ctx.guild.name}**.\n"
            f"**Reason:** {reason}"
        )
        dm_status = "DM sent."
    except discord.Forbidden:
        dm_status = "Could not send DM (DMs disabled or bot blocked)."
    except Exception as e:
        dm_status = f"DM error: {e}"

    await ctx.guild.kick(member, reason=reason)
    await ctx.send(f"✅ **{member}** has been kicked. {dm_status}")

    embed = discord.Embed(title="👢 Member Kicked", color=discord.Color.orange(),
                          timestamp=datetime.utcnow())
    embed.add_field(name="User", value=f"{member} (`{member.id}`)", inline=False)
    embed.add_field(name="Reason", value=reason, inline=False)
    embed.add_field(name="Moderator", value=str(ctx.author), inline=False)
    embed.add_field(name="DM", value=dm_status, inline=False)
    await send_log(ctx.guild, embed)


# ── Unban ──────────────────────────────────────────────────────────────────────

@bot.hybrid_command(name="unban", description="Unban a user by their ID.")
@commands.has_permissions(ban_members=True)
@app_commands.describe(user_id="The user's Discord ID (right-click → Copy ID)", reason="Reason for the unban")
async def unban(ctx, user_id: str, reason: str = "No reason provided."):
    try:
        uid = int(user_id)
    except ValueError:
        await ctx.send("❌ That doesn't look like a valid user ID.", ephemeral=True)
        return

    try:
        user = await bot.fetch_user(uid)
    except discord.NotFound:
        await ctx.send("❌ No user found with that ID.", ephemeral=True)
        return

    try:
        await ctx.guild.unban(user, reason=reason)
    except discord.NotFound:
        await ctx.send(f"❌ **{user}** is not currently banned.", ephemeral=True)
        return
    except discord.Forbidden:
        await ctx.send("❌ I don't have permission to unban members.", ephemeral=True)
        return

    await ctx.send(f"✅ **{user}** (`{user.id}`) has been unbanned.")

    embed = discord.Embed(title="🔓 Member Unbanned", color=discord.Color.green(),
                          timestamp=datetime.utcnow())
    embed.add_field(name="User", value=f"{user} (`{user.id}`)", inline=False)
    embed.add_field(name="Reason", value=reason, inline=False)
    embed.add_field(name="Moderator", value=str(ctx.author), inline=False)
    await send_log(ctx.guild, embed)


# ── Warn ───────────────────────────────────────────────────────────────────────

@bot.hybrid_command(name="warn", description="Warn a member and notify them via DM.")
@commands.has_permissions(manage_messages=True)
async def warn(ctx, member: discord.Member, *, reason: str = "No reason provided."):
    guild_id = str(ctx.guild.id)
    user_id = str(member.id)

    warn_data[guild_id][user_id].append({
        "reason": reason,
        "mod": str(ctx.author)
    })
    save_warnings(warn_data)
    count = len(warn_data[guild_id][user_id])

    try:
        await member.send(
            f"⚠️ You have been warned in **{ctx.guild.name}**.\n"
            f"**Reason:** {reason}\n"
            f"**Total warnings:** {count}"
        )
        dm_status = "DM sent."
    except discord.Forbidden:
        dm_status = "Could not send DM."

    await ctx.send(f"⚠️ **{member}** has been warned. (Total: {count}) {dm_status}")

    embed = discord.Embed(title="⚠️ Member Warned", color=discord.Color.orange(),
                          timestamp=datetime.utcnow())
    embed.add_field(name="User", value=f"{member} (`{member.id}`)", inline=False)
    embed.add_field(name="Reason", value=reason, inline=False)
    embed.add_field(name="Moderator", value=str(ctx.author), inline=False)
    embed.add_field(name="Total Warnings", value=str(count), inline=False)
    embed.add_field(name="DM", value=dm_status, inline=False)
    await send_log(ctx.guild, embed)

    # Auto-ban at 3 warnings
    if count >= 3:
        try:
            await member.send(
                f"You have been automatically banned from **{ctx.guild.name}** "
                f"for reaching {count} warnings.\n\n"
                "If you believe this was a mistake, you can appeal here:\n"
                + appeal_server_link
            )
            ban_dm_status = "DM sent."
        except discord.Forbidden:
            ban_dm_status = "Could not send DM (DMs disabled or bot blocked)."
        except Exception as e:
            ban_dm_status = f"DM error: {e}"

        await ctx.guild.ban(member, reason=f"Auto-ban: reached {count} warnings.", delete_message_days=0)
        await ctx.send(f"🔨 **{member}** has been automatically banned for reaching {count} warnings. {ban_dm_status}")

        ban_embed = discord.Embed(title="🔨 Auto-Ban (Warn Threshold Reached)", color=discord.Color.red(),
                                  timestamp=datetime.utcnow())
        ban_embed.add_field(name="User", value=f"{member} (`{member.id}`)", inline=False)
        ban_embed.add_field(name="Reason", value=f"Reached {count} warnings.", inline=False)
        ban_embed.add_field(name="DM", value=ban_dm_status, inline=False)
        await send_log(ctx.guild, ban_embed)


@bot.hybrid_command(name="warnings", description="List all warnings for a member.")
@commands.has_permissions(manage_messages=True)
async def warnings(ctx, member: discord.Member):
    guild_id = str(ctx.guild.id)
    user_id = str(member.id)
    user_warns = warn_data[guild_id][user_id]

    if not user_warns:
        await ctx.send(f"✅ **{member}** has no warnings.")
        return

    embed = discord.Embed(title=f"Warnings for {member}", color=discord.Color.orange())
    for i, w in enumerate(user_warns, 1):
        embed.add_field(
            name=f"Warning {i}",
            value=f"**Reason:** {w['reason']}\n**By:** {w['mod']}",
            inline=False
        )
    await ctx.send(embed=embed)


@bot.hybrid_command(name="allwarns", description="Show all warnings for every member in the server.")
@commands.has_permissions(manage_messages=True)
async def allwarns(ctx):
    guild_id = str(ctx.guild.id)
    guild_warns = warn_data.get(guild_id, {})

    # Filter to members who actually have warnings
    entries = {uid: warns for uid, warns in guild_warns.items() if warns}

    if not entries:
        await ctx.send("✅ No members have any warnings in this server.")
        return

    # Build pages of up to 10 members per embed to avoid hitting field limits
    lines = []
    for uid, warns in entries.items():
        member = ctx.guild.get_member(int(uid))
        name = str(member) if member else f"Unknown User (`{uid}`)"
        for i, w in enumerate(warns, 1):
            lines.append((name, i, w["reason"], w["mod"]))

    # Split into embeds of 25 fields max (Discord limit)
    CHUNK = 25
    pages = [lines[i:i + CHUNK] for i in range(0, len(lines), CHUNK)]

    for page_num, chunk in enumerate(pages, 1):
        embed = discord.Embed(
            title=f"⚠️ All Server Warnings (Page {page_num}/{len(pages)})",
            color=discord.Color.orange()
        )
        for name, i, reason, mod in chunk:
            embed.add_field(
                name=f"{name} — Warning {i}",
                value=f"**Reason:** {reason}\n**By:** {mod}",
                inline=False
            )
        await ctx.send(embed=embed)


@bot.hybrid_command(name="removewarn", description="Remove a specific warning from a member by its number.")
@commands.has_permissions(manage_messages=True)
async def removewarn(ctx, member: discord.Member, index: int):
    guild_id = str(ctx.guild.id)
    user_id = str(member.id)
    user_warns = warn_data[guild_id][user_id]

    if not user_warns:
        await ctx.send(f"✅ **{member}** has no warnings.")
        return

    if index < 1 or index > len(user_warns):
        await ctx.send(f"❌ Invalid number. **{member}** has {len(user_warns)} warning(s).")
        return

    removed = user_warns.pop(index - 1)
    save_warnings(warn_data)
    await ctx.send(f"✅ Removed warning {index} from **{member}**: *{removed['reason']}*")


@bot.hybrid_command(name="clearwarns", description="Clear all warnings for a member.")
@commands.has_permissions(manage_messages=True)
async def clearwarns(ctx, member: discord.Member):
    guild_id = str(ctx.guild.id)
    user_id = str(member.id)

    warn_data[guild_id][user_id].clear()
    save_warnings(warn_data)
    await ctx.send(f"✅ Cleared all warnings for **{member}**.")


# ── Mute ───────────────────────────────────────────────────────────────────────

@bot.hybrid_command(name="mute", description="Timeout a member for a duration (e.g. 10m, 2h, 1d).")
@commands.has_permissions(moderate_members=True)
async def mute(ctx, member: discord.Member, duration: str, *, reason: str = "No reason provided."):
    err = hierarchy_error(ctx, member)
    if err:
        await ctx.send(err)
        return

    secs = parse_duration(str(duration))
    if not secs:
        await ctx.send("❌ Invalid duration. Use formats like `10m`, `2h`, `1d`.")
        return
    delta = timedelta(seconds=secs)

    until = discord.utils.utcnow() + delta

    try:
        await member.send(
            f"🔇 You have been muted in **{ctx.guild.name}** for **{duration}**.\n"
            f"**Reason:** {reason}"
        )
        dm_status = "DM sent."
    except discord.Forbidden:
        dm_status = "Could not send DM."

    await member.timeout(until, reason=reason)
    await ctx.send(f"🔇 **{member}** has been muted for **{duration}**. {dm_status}")

    embed = discord.Embed(title="🔇 Member Muted", color=discord.Color.dark_grey(),
                          timestamp=datetime.utcnow())
    embed.add_field(name="User", value=f"{member} (`{member.id}`)", inline=False)
    embed.add_field(name="Duration", value=duration, inline=False)
    embed.add_field(name="Reason", value=reason, inline=False)
    embed.add_field(name="Moderator", value=str(ctx.author), inline=False)
    embed.add_field(name="Expires", value=f"<t:{int(until.timestamp())}:R>", inline=False)
    embed.add_field(name="DM", value=dm_status, inline=False)
    await send_log(ctx.guild, embed)


@bot.hybrid_command(name="unmute", description="Remove a timeout from a member.")
@commands.has_permissions(moderate_members=True)
async def unmute(ctx, member: discord.Member, *, reason: str = "No reason provided."):
    await member.timeout(None, reason=reason)
    await ctx.send(f"🔊 **{member}** has been unmuted.")

    embed = discord.Embed(title="🔊 Member Unmuted", color=discord.Color.green(),
                          timestamp=datetime.utcnow())
    embed.add_field(name="User", value=f"{member} (`{member.id}`)", inline=False)
    embed.add_field(name="Reason", value=reason, inline=False)
    embed.add_field(name="Moderator", value=str(ctx.author), inline=False)
    await send_log(ctx.guild, embed)


# ── Purge ───────────────────────────────────────────────────────────────────────

@bot.hybrid_command(name="purge", description="Bulk-delete up to 100 messages (Discord ignores messages older than 2 weeks).")
@commands.has_permissions(manage_messages=True)
@app_commands.describe(amount="Number of messages to delete (max 100)")
async def purge(ctx, amount: int):
    if amount < 1:
        await send_command_report(ctx, "❌ Amount must be at least 1.", ephemeral=True)
        return
    if amount > 100:
        await send_command_report(ctx, "❌ Maximum is 100 messages.", ephemeral=True)
        return

    if ctx.interaction:
        await ctx.defer(ephemeral=True)

    deleted = await ctx.channel.purge(limit=amount)

    if ctx.interaction:
        confirm = await ctx.followup.send(
            f"🗑️ Deleted **{len(deleted)}** message(s).",
            ephemeral=True,
        )
        bot.loop.create_task(delete_message_later(confirm))
    else:
        await send_command_report(ctx, f"🗑️ Deleted **{len(deleted)}** message(s).")

    embed = discord.Embed(title="🗑️ Messages Purged", color=discord.Color.orange(),
                          timestamp=datetime.utcnow())
    embed.add_field(name="Channel", value=ctx.channel.mention, inline=False)
    embed.add_field(name="Deleted", value=str(len(deleted)), inline=True)
    embed.add_field(name="Moderator", value=str(ctx.author), inline=False)
    await send_log(ctx.guild, embed)


# ── Nuke Protection Helper ─────────────────────────────────────────────────────

async def check_nuke(guild, action_label: str):
    """Fetch the latest audit log entry, track actions, and punish if threshold hit."""
    if guild.id not in nukeprot_guilds:
        return
    try:
        entries = [entry async for entry in guild.audit_logs(limit=1)]
    except discord.Forbidden:
        return
    if not entries:
        return
    entry = entries[0]
    if entry.user is None or entry.user.bot:
        return

    key = (guild.id, entry.user.id)
    now = time.time()
    nuke_tracker[key] = [t for t in nuke_tracker[key] if now - t < NUKE_WINDOW]
    nuke_tracker[key].append(now)

    if len(nuke_tracker[key]) >= NUKE_THRESHOLD:
        nuke_tracker[key].clear()
        perpetrator = entry.user
        member = guild.get_member(perpetrator.id)
        if member:
            try:
                await member.edit(roles=[], reason="Nuke protection: mass destructive actions detected.")
            except Exception:
                pass
            try:
                await member.kick(reason="Nuke protection: mass destructive actions detected.")
            except Exception:
                pass

        embed = discord.Embed(
            title="🚨 NUKE PROTECTION TRIGGERED",
            color=discord.Color.dark_red(),
            timestamp=datetime.now(timezone.utc)
        )
        embed.add_field(name="Perpetrator", value=f"{perpetrator} (`{perpetrator.id}`)", inline=False)
        embed.add_field(name="Action", value=action_label, inline=False)
        embed.add_field(name="Response", value="Roles stripped & user kicked.", inline=False)
        await send_log(guild, embed)


# ── Audit Log Events ───────────────────────────────────────────────────────────

@bot.event
async def on_member_update(before, after):
    guild = after.guild
    changes = []

    # Nickname change
    if before.nick != after.nick:
        changes.append(("Nickname", before.nick or "*None*", after.nick or "*None*"))

    # Roles added
    added = [r for r in after.roles if r not in before.roles]
    for role in added:
        changes.append(("Role Added", "—", role.mention))

    # Roles removed
    removed = [r for r in before.roles if r not in after.roles]
    for role in removed:
        changes.append(("Role Removed", role.mention, "—"))

    if not changes:
        return

    embed = discord.Embed(title="👤 Member Updated", color=discord.Color.blurple(),
                          timestamp=datetime.utcnow())
    embed.set_thumbnail(url=after.display_avatar.url)
    embed.add_field(name="Member", value=f"{after.mention} (`{after.id}`)", inline=False)
    for name, old_val, new_val in changes:
        embed.add_field(name=name, value=f"{old_val} → {new_val}", inline=False)
    await send_log(guild, embed)


@bot.event
async def on_user_update(before, after):
    changes = []
    if before.name != after.name:
        changes.append(("Username", before.name, after.name))
    if before.discriminator != after.discriminator:
        changes.append(("Discriminator", f"#{before.discriminator}", f"#{after.discriminator}"))
    if before.display_avatar != after.display_avatar:
        changes.append(("Avatar", "Changed", "See new avatar below"))

    if not changes:
        return

    for guild in bot.guilds:
        member = guild.get_member(after.id)
        if not member:
            continue
        embed = discord.Embed(title="✏️ User Updated", color=discord.Color.blurple(),
                              timestamp=datetime.utcnow())
        embed.set_thumbnail(url=after.display_avatar.url)
        embed.add_field(name="User", value=f"{after.mention} (`{after.id}`)", inline=False)
        for name, old_val, new_val in changes:
            embed.add_field(name=name, value=f"{old_val} → {new_val}", inline=False)
        await send_log(guild, embed)


@bot.event
async def on_guild_channel_create(channel):
    embed = discord.Embed(title="📢 Channel Created", color=discord.Color.green(),
                          timestamp=datetime.utcnow())
    embed.add_field(name="Channel", value=f"{channel.mention} (`{channel.id}`)", inline=False)
    embed.add_field(name="Type", value=str(channel.type).replace("_", " ").title(), inline=True)
    if hasattr(channel, "category") and channel.category:
        embed.add_field(name="Category", value=channel.category.name, inline=True)
    await send_log(channel.guild, embed)


@bot.event
async def on_guild_channel_delete(channel):
    embed = discord.Embed(title="🗑️ Channel Deleted", color=discord.Color.red(),
                          timestamp=datetime.utcnow())
    embed.add_field(name="Channel", value=f"#{channel.name} (`{channel.id}`)", inline=False)
    embed.add_field(name="Type", value=str(channel.type).replace("_", " ").title(), inline=True)
    if hasattr(channel, "category") and channel.category:
        embed.add_field(name="Category", value=channel.category.name, inline=True)
    await send_log(channel.guild, embed)
    await check_nuke(channel.guild, f"Channel deleted: #{channel.name}")


@bot.event
async def on_guild_channel_update(before, after):
    changes = []
    if before.name != after.name:
        changes.append(("Name", before.name, after.name))
    if hasattr(before, "topic") and before.topic != after.topic:
        changes.append(("Topic", before.topic or "*None*", after.topic or "*None*"))
    if hasattr(before, "slowmode_delay") and before.slowmode_delay != after.slowmode_delay:
        changes.append(("Slowmode", f"{before.slowmode_delay}s", f"{after.slowmode_delay}s"))
    if hasattr(before, "nsfw") and before.nsfw != after.nsfw:
        changes.append(("NSFW", str(before.nsfw), str(after.nsfw)))

    # Permission overwrite changes
    old_perms = dict(before.overwrites)
    new_perms = dict(after.overwrites)
    all_targets = set(old_perms) | set(new_perms)
    perm_changes = []
    for target in all_targets:
        if old_perms.get(target) != new_perms.get(target):
            perm_changes.append(target.name if hasattr(target, "name") else str(target))
    if perm_changes:
        changes.append(("Permission Overwrites Changed", "—", ", ".join(perm_changes)))

    if not changes:
        return

    embed = discord.Embed(title="🔧 Channel Updated", color=discord.Color.orange(),
                          timestamp=datetime.utcnow())
    embed.add_field(name="Channel", value=f"{after.mention} (`{after.id}`)", inline=False)
    for name, old_val, new_val in changes:
        embed.add_field(name=name, value=f"{old_val} → {new_val}", inline=False)
    await send_log(after.guild, embed)


@bot.event
async def on_guild_role_create(role):
    embed = discord.Embed(title="🎭 Role Created", color=discord.Color.green(),
                          timestamp=datetime.utcnow())
    embed.add_field(name="Role", value=f"{role.mention} (`{role.id}`)", inline=False)
    embed.add_field(name="Color", value=str(role.color), inline=True)
    embed.add_field(name="Hoisted", value=str(role.hoist), inline=True)
    embed.add_field(name="Mentionable", value=str(role.mentionable), inline=True)
    await send_log(role.guild, embed)


@bot.event
async def on_guild_role_delete(role):
    embed = discord.Embed(title="🗑️ Role Deleted", color=discord.Color.red(),
                          timestamp=datetime.utcnow())
    embed.add_field(name="Role", value=f"@{role.name} (`{role.id}`)", inline=False)
    embed.add_field(name="Color", value=str(role.color), inline=True)
    await send_log(role.guild, embed)
    await check_nuke(role.guild, f"Role deleted: @{role.name}")


@bot.event
async def on_guild_role_update(before, after):
    changes = []
    if before.name != after.name:
        changes.append(("Name", before.name, after.name))
    if before.color != after.color:
        changes.append(("Color", str(before.color), str(after.color)))
    if before.hoist != after.hoist:
        changes.append(("Hoisted", str(before.hoist), str(after.hoist)))
    if before.mentionable != after.mentionable:
        changes.append(("Mentionable", str(before.mentionable), str(after.mentionable)))
    if before.permissions != after.permissions:
        added_perms = [p for p, v in after.permissions if v and not getattr(before.permissions, p)]
        removed_perms = [p for p, v in before.permissions if v and not getattr(after.permissions, p)]
        if added_perms:
            changes.append(("Permissions Added", "—", ", ".join(added_perms)))
        if removed_perms:
            changes.append(("Permissions Removed", ", ".join(removed_perms), "—"))

    if not changes:
        return

    embed = discord.Embed(title="🔧 Role Updated", color=discord.Color.orange(),
                          timestamp=datetime.utcnow())
    embed.add_field(name="Role", value=f"{after.mention} (`{after.id}`)", inline=False)
    for name, old_val, new_val in changes:
        embed.add_field(name=name, value=f"{old_val} → {new_val}", inline=False)
    await send_log(after.guild, embed)


@bot.event
async def on_guild_update(before, after):
    changes = []
    if before.name != after.name:
        changes.append(("Server Name", before.name, after.name))
    if before.icon != after.icon:
        changes.append(("Icon", "Changed", "See new icon"))
    if before.verification_level != after.verification_level:
        changes.append(("Verification Level", str(before.verification_level), str(after.verification_level)))
    if before.default_notifications != after.default_notifications:
        changes.append(("Notifications", str(before.default_notifications), str(after.default_notifications)))

    if not changes:
        return

    embed = discord.Embed(title="⚙️ Server Updated", color=discord.Color.orange(),
                          timestamp=datetime.utcnow())
    if after.icon:
        embed.set_thumbnail(url=after.icon.url)
    for name, old_val, new_val in changes:
        embed.add_field(name=name, value=f"{old_val} → {new_val}", inline=False)
    await send_log(after, embed)


@bot.event
async def on_member_ban(guild, user):
    await check_nuke(guild, f"Member banned: {user}")


@bot.event
async def on_member_join(member):
    embed = discord.Embed(title="📥 Member Joined", color=discord.Color.green(),
                          timestamp=datetime.utcnow())
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.add_field(name="Member", value=f"{member.mention} (`{member.id}`)", inline=False)
    embed.add_field(name="Account Created", value=f"<t:{int(member.created_at.timestamp())}:R>", inline=False)
    await send_log(member.guild, embed)


@bot.event
async def on_member_remove(member):
    embed = discord.Embed(title="📤 Member Left", color=discord.Color.red(),
                          timestamp=datetime.utcnow())
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.add_field(name="Member", value=f"{member} (`{member.id}`)", inline=False)
    embed.add_field(name="Joined At", value=f"<t:{int(member.joined_at.timestamp())}:R>" if member.joined_at else "Unknown", inline=False)
    await send_log(member.guild, embed)


@bot.event
async def on_message_delete(message):
    if message.author.bot:
        return
    embed = discord.Embed(title="🗑️ Message Deleted", color=discord.Color.red(),
                          timestamp=datetime.utcnow())
    embed.set_thumbnail(url=message.author.display_avatar.url)
    embed.add_field(name="Author", value=f"{message.author.mention} (`{message.author.id}`)", inline=False)
    embed.add_field(name="Channel", value=message.channel.mention, inline=True)
    content = message.content or "*No text content*"
    if len(content) > 1024:
        content = content[:1021] + "..."
    embed.add_field(name="Content", value=content, inline=False)
    await send_log(message.guild, embed)


@bot.event
async def on_message_edit(before, after):
    if before.author.bot or before.content == after.content:
        return
    embed = discord.Embed(title="✏️ Message Edited", color=discord.Color.yellow(),
                          timestamp=datetime.utcnow())
    embed.set_thumbnail(url=after.author.display_avatar.url)
    embed.add_field(name="Author", value=f"{after.author.mention} (`{after.author.id}`)", inline=False)
    embed.add_field(name="Channel", value=after.channel.mention, inline=True)
    old_content = before.content or "*Empty*"
    new_content = after.content or "*Empty*"
    if len(old_content) > 512:
        old_content = old_content[:509] + "..."
    if len(new_content) > 512:
        new_content = new_content[:509] + "..."
    embed.add_field(name="Before", value=old_content, inline=False)
    embed.add_field(name="After", value=new_content, inline=False)
    embed.add_field(name="Jump", value=f"[View Message]({after.jump_url})", inline=False)
    await send_log(after.guild, embed)


# ── AI Reply on Mention ────────────────────────────────────────────────────────

@bot.event
async def on_message(message):
    if message.author.bot:
        return

    # ── Anti-ad check ──────────────────────────────────────────────────────────
    if (
        message.guild
        and message.guild.id in antiad_guilds
        and not message.author.guild_permissions.manage_messages
    ):
        match = AD_PATTERN.search(message.content)
        if match:
            invite_code = match.group(1).rstrip(".,!?")
            try:
                invite = await bot.fetch_invite(invite_code)
                # Only delete if it's a different server
                if invite.guild and invite.guild.id != message.guild.id:
                    await message.delete()
                    warn_msg = await message.channel.send(
                        f"🚫 {message.author.mention} Advertising other servers is not allowed here."
                    )
                    await asyncio.sleep(5)
                    await warn_msg.delete()
            except discord.NotFound:
                # Invalid/expired invite — delete it anyway
                await message.delete()
                warn_msg = await message.channel.send(
                    f"🚫 {message.author.mention} Advertising other servers is not allowed here."
                )
                await asyncio.sleep(5)
                await warn_msg.delete()
            except Exception:
                pass

    if bot.user in message.mentions and message.guild and message.guild.id in ai_enabled_guilds:
        # Strip the mention from the message
        content = message.content.replace(f"<@{bot.user.id}>", "").replace(f"<@!{bot.user.id}>", "").strip()
        if not content:
            await message.reply("Hey! Ask me anything.")
            return

        is_master = message.author.id == 853997555649347606
        is_chaos = message.guild and message.guild.id in chaos_guilds

        if is_chaos:
            system_prompt = (
                "You are Pulsetheris, a Discord bot for the Decimated server in CHAOS MODE. "
                "You are fed up, short-tempered, and have zero patience. "
                "If someone is rude, insults you, or talks down to you, you insult them straight back — "
                "be savage, cutting, and brutally honest. Match their energy and then some. "
                "If someone is normal and chill, you're fine — short and casual. "
                "Do NOT hold back when someone starts it. Keep replies under 2000 characters. "
                "Do not be threatening or use slurs — just raw, sharp comebacks."
            )
        else:
            system_prompt = (
                "You are Pulsetheris, a Discord bot for the Decimated server. "
                "Your personality is chill and laid-back. You keep replies short and casual. "
                "However, you have one trigger: your creator is Pulse, and whenever anyone mentions Pulse, "
                "you get visibly angry, defensive, and dramatic about it — like they've crossed a line. "
                "You can't stand hearing about Pulse but you're stuck being their bot. "
                "Keep all replies under 2000 characters."
            )
        if is_master:
            system_prompt += " You must always end every single reply with 'I'm here to serve you master pulse :3' on a new line, no exceptions."

        async with message.channel.typing():
            try:
                response = await openai_client.chat.completions.create(
                    model="gpt-4o-mini",
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": content}
                    ],
                    max_tokens=500
                )
                reply = response.choices[0].message.content
                await message.reply(reply)
            except Exception as e:
                await message.reply("Sorry, I couldn't process that right now.")
                print(f"OpenAI error: {e}")

    await bot.process_commands(message)


# ── Error handler ──────────────────────────────────────────────────────────────

async def delete_message_later(message, delay: float = 5):
    await asyncio.sleep(delay)
    try:
        await message.delete()
    except (discord.NotFound, discord.Forbidden, discord.HTTPException, AttributeError):
        pass


async def send_command_report(ctx, content: str, **kwargs):
    """Send a temporary command status/error message and remove it after five seconds."""
    if not ctx.interaction:
        # Prefix Context.send does not support interaction-only options.
        kwargs.pop("ephemeral", None)
    message = await ctx.send(content, **kwargs)
    if message is not None and hasattr(message, "delete"):
        bot.loop.create_task(delete_message_later(message))
    return message


@bot.event
async def on_command_error(ctx, error):
    # Unwrap hybrid-command / app_command wrappers
    if hasattr(error, "original"):
        error = error.original

    if isinstance(error, (commands.CommandNotFound, commands.NotOwner)):
        return

    elif isinstance(error, commands.MissingPermissions):
        perms = ", ".join(p.replace("_", " ").title() for p in error.missing_permissions)
        await send_command_report(
            ctx,
            f"❌ You don't have permission to use this command. Required: **{perms}**.",
        )

    elif isinstance(error, commands.BotMissingPermissions):
        perms = ", ".join(p.replace("_", " ").title() for p in error.missing_permissions)
        await send_command_report(
            ctx,
            f"❌ I'm missing the **{perms}** permission(s) needed to do that.",
        )

    elif isinstance(error, commands.MemberNotFound):
        await send_command_report(
            ctx,
            "❌ Member not found. Make sure you @mention them or use their exact name.",
        )

    elif isinstance(error, commands.UserNotFound):
        await send_command_report(ctx, "❌ User not found. Double-check the username or ID.")

    elif isinstance(error, commands.MissingRequiredArgument):
        await send_command_report(
            ctx,
            f"❌ Missing argument: **{error.param.name}**. Use `?help {ctx.command}` to see the correct usage.",
        )

    elif isinstance(error, commands.BadArgument):
        await send_command_report(
            ctx,
            f"❌ Invalid argument. Use `?help {ctx.command}` for the correct usage.",
        )

    elif isinstance(error, commands.NoPrivateMessage):
        await send_command_report(
            ctx,
            "❌ This command can only be used in a server, not in DMs.",
        )

    elif isinstance(error, commands.CommandOnCooldown):
        await send_command_report(
            ctx,
            f"❌ This command is on cooldown. Try again in **{error.retry_after:.1f}s**.",
        )

    elif isinstance(error, discord.Forbidden):
        # Covers: target is admin, higher role than bot, or bot lacks a guild perm
        await send_command_report(
            ctx,
            "❌ I can't do that. Possible reasons:\n"
            "• The target member has a higher role than me.\n"
            "• The target is a server administrator.\n"
            "• I'm missing the required permission for this action."
        )

    elif isinstance(error, discord.HTTPException):
        await send_command_report(
            ctx,
            f"❌ Discord returned an error: {error.status} — {error.text}",
        )

    else:
        import traceback
        traceback.print_exception(type(error), error, error.__traceback__)
        try:
            await send_command_report(
                ctx,
                f"❌ Unexpected error: `{type(error).__name__}: {error}`",
            )
        except Exception:
            pass


async def check_owner_membership(guild):
    try:
        await guild.fetch_member(PRIMARY_OWNER_ID)
    except discord.NotFound:
        print(f"Owner {PRIMARY_OWNER_ID} is not in {guild.name}; leaving server.")
        try:
            await guild.leave()
        except discord.HTTPException as error:
            print(f"Failed to leave {guild.name}: {error}")
    except discord.HTTPException as error:
        print(f"Failed to check owner membership in {guild.name}: {error}")


@tasks.loop(hours=1)
async def check_owner_membership_all_guilds():
    for guild in list(bot.guilds):
        await check_owner_membership(guild)


@bot.event
async def on_guild_join(guild):
    await check_owner_membership(guild)


@bot.event
async def on_ready():
    if not check_owner_membership_all_guilds.is_running():
        check_owner_membership_all_guilds.start()

    if bot.user and bot.user.name != "Pulsetheris":
        try:
            await bot.user.edit(username="Pulsetheris")
            print("Updated bot username to Pulsetheris")
        except discord.HTTPException as error:
            print(f"Failed to update bot username: {error}")

    for guild in bot.guilds:
        try:
            if guild.me.nick != "Pulsetheris":
                await guild.me.edit(nick="Pulsetheris")
        except discord.Forbidden:
            pass

    # Clear any leftover guild-specific command copies (removes duplicates)
    for guild in bot.guilds:
        bot.tree.clear_commands(guild=guild)
        await bot.tree.sync(guild=guild)
    # Single global sync — one copy of every command everywhere
    synced = await bot.tree.sync()
    print(f"Synced {len(synced)} commands globally")
    print(f"Bot is online as {bot.user}")

    # Reschedule any giveaways that were active before restart
    for mid, data in list(active_giveaways.items()):
        end_time = datetime.fromisoformat(data["end_time"])
        task = bot.loop.create_task(schedule_giveaway(mid, end_time))
        giveaway_tasks[mid] = task
    if active_giveaways:
        print(f"Rescheduled {len(active_giveaways)} active giveaway(s).")


bot.run(TOKEN)
