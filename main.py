"""บอทดิสคอร์ดดูแลเซิร์ฟเวอร์"""
import asyncio
import copy
import json
import os
import re
import threading
import time
import urllib.request
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# ============================================================
#  ตั้งค่าหลักของบอท
# ============================================================
TOKEN = (os.getenv("DISCORD_TOKEN") or os.getenv("BOT_TOKEN") or "").strip()
DATA_FILE = "data.json"
RR_DATA_FILE = "reactionrole.json"
BLUE = discord.Color.from_rgb(52, 152, 255)
MAX_ROLES = 20

DEFAULTS = {
    "admins": [],          # รายชื่อ ID คนที่บอทจะไม่ลงโทษ
    "log_channel": None,   # ID ห้องแจ้งเตือนการทำผิดกฎและบทลงโทษ
    "badwords": [],        # รายการคำต้องห้าม
    "antispam": {
        "enabled": True,
        "max_messages": 5,      # พิมพ์เกินกี่ข้อความ
        "interval": 6,          # ภายในกี่วินาที
        "repeat_limit": 3,      # พิมพ์ซ้ำกี่ครั้ง (ภายใน 30 วิ)
        "max_length": 1500,     # ข้อความยาวเกินกี่ตัวอักษร
        "timeout_minutes": 10,  # โดนปิดปากกี่นาที
    },
    "linkblock": {"invite": False, "all": False},
    "tempbans": {},        # เก็บรายชื่อคนที่โดนแบนแบบมีเวลา
    "tiktok_lives": {},    # เก็บช่อง TikTok ที่ให้แจ้งเตือนเวลาไลฟ์
}


# ============================================================
#  เว็บเซิร์ฟเวอร์ขนาดเล็กสำหรับโฮสต์ 24 ชม. (Health Check)
# ============================================================
class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"Bot is running 24/7")

    def log_message(self, format, *args):
        return


def start_keep_alive():
    port = int(os.getenv("PORT", "8080"))
    try:
        server = HTTPServer(("0.0.0.0", port), _HealthHandler)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        print(f"🌐 เปิดพอร์ตเช็กสถานะโฮสต์ 24 ชม. ที่พอร์ต {port}")
    except OSError:
        pass


# ============================================================
#  ระบบบันทึกข้อมูลลงไฟล์ data.json
# ============================================================
def load_data():
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


DATA = load_data()


def save_data():
    tmp = DATA_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(DATA, f, ensure_ascii=False, indent=2)
    os.replace(tmp, DATA_FILE)


def gdata(guild_id: int) -> dict:
    d = DATA.setdefault(str(guild_id), {})
    for k, v in DEFAULTS.items():
        if k not in d:
            d[k] = copy.deepcopy(v)
        elif isinstance(v, dict):
            for kk, vv in v.items():
                d[k].setdefault(kk, copy.deepcopy(vv))
    return d


# ============================================================
#  ตัวบอทและสิทธิ์คำสั่ง
# ============================================================
intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.reactions = True


class Bot(commands.Bot):
    async def setup_hook(self):
        await self.add_cog(ReactionRole(self))
        await self.tree.sync()
        tempban_loop.start()
        tiktok_live_loop.start()


bot = Bot(command_prefix=commands.when_mentioned, intents=intents)
tree = bot.tree


def admin_only(f):
    f = app_commands.checks.has_permissions(administrator=True)(f)
    f = app_commands.default_permissions(administrator=True)(f)
    f = app_commands.guild_only()(f)
    return f


@tree.error
async def on_app_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        msg = "❌ คำสั่งนี้ใช้ได้เฉพาะผู้ดูแล (Administrator) เท่านั้น"
    else:
        msg = f"❌ เกิดข้อผิดพลาด: {error}"
        print("Error:", repr(error))
    try:
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
    except discord.HTTPException:
        pass


# ============================================================
#  ฟังก์ชันช่วย (แจ้งเตือนห้อง Log / ลบข้อความ / เช็กสิทธิ์)
# ============================================================
async def send_mod_log(
    guild: discord.Guild,
    title: str,
    color: discord.Color,
    user: Optional[discord.abc.Snowflake] = None,
    moderator: Optional[discord.abc.Snowflake] = None,
    reason: Optional[str] = None,
    extra: Optional[str] = None,
):
    """ส่งบันทึกการลงโทษและการทำผิดกฎไปยังห้องแจ้งเตือนที่ตั้งค่าไว้"""
    g = gdata(guild.id)
    ch_id = g.get("log_channel")
    if not ch_id:
        return
    ch = guild.get_channel(int(ch_id))
    if not isinstance(ch, discord.TextChannel):
        return
    emb = discord.Embed(title=title, color=color, timestamp=datetime.now(timezone.utc))
    if user is not None:
        mention = getattr(user, "mention", f"<@{user.id}>")
        emb.add_field(name="ผู้ใช้", value=f"{mention} (`{user.id}`)", inline=True)
    if moderator is not None:
        mod_mention = getattr(moderator, "mention", f"<@{moderator.id}>")
        emb.add_field(name="ผู้ดำเนินการ", value=mod_mention, inline=True)
    if reason:
        emb.add_field(name="รายละเอียด / เหตุผล", value=reason[:1024], inline=False)
    if extra:
        emb.add_field(name="ข้อมูลเพิ่มเติม", value=extra[:1024], inline=False)
    try:
        await ch.send(embed=emb)
    except (discord.Forbidden, discord.HTTPException):
        pass


def is_exempt(member) -> bool:
    if member is None or getattr(member, "bot", False):
        return True
    g = gdata(member.guild.id)
    return member.id == member.guild.owner_id or member.id in g["admins"]


def fmt_remaining(seconds: float) -> str:
    seconds = max(0, int(seconds))
    d, r = divmod(seconds, 86400)
    h, r = divmod(r, 3600)
    m, _ = divmod(r, 60)
    parts = []
    if d:
        parts.append(f"{d} วัน")
    if h:
        parts.append(f"{h} ชม.")
    if m or not parts:
        parts.append(f"{m} นาที")
    return " ".join(parts)


async def safe_delete(message: discord.Message):
    try:
        await message.delete()
    except (discord.Forbidden, discord.NotFound, discord.HTTPException):
        pass


async def notice(channel, text: str, seconds: int = 8):
    try:
        await channel.send(text, delete_after=seconds)
    except discord.HTTPException:
        pass


def punish_check(interaction: discord.Interaction, member: discord.Member) -> Optional[str]:
    guild = interaction.guild
    if member.id == interaction.user.id:
        return "❌ ไม่สามารถทำกับตัวเองได้"
    if member.id == bot.user.id:
        return "❌ ไม่สามารถทำกับบอทได้"
    if is_exempt(member):
        return "❌ ผู้ใช้นี้อยู่ในรายชื่อแอดมินที่ยกเว้น (หรือเป็นเจ้าของเซิร์ฟเวอร์)"
    if interaction.user.id != guild.owner_id and member.top_role >= interaction.user.top_role:
        return "❌ ยศของผู้ใช้นี้สูงกว่าหรือเท่ากับคุณ"
    if member.top_role >= guild.me.top_role:
        return "❌ ยศของผู้ใช้นี้สูงกว่าบอท ย้ายยศบอทขึ้นไปให้สูงกว่าก่อน"
    return None


async def dm_user(user, embed: discord.Embed):
    try:
        await user.send(embed=embed)
        return True
    except (discord.Forbidden, discord.HTTPException):
        return False


# ============================================================
#  1) ตั้งค่าห้องแจ้งเตือนการทำผิดกฎ (/setlog)
# ============================================================
@tree.command(name="setlog", description="ตั้งห้องแจ้งเตือนเวลาคนโดนแบน ปิดปาก หรือทำผิดกฎ (ไม่เลือกห้อง = ปิด)")
@admin_only
@app_commands.describe(channel="เลือกห้องแจ้งเตือน (เว้นว่างไว้หากต้องการปิดการแจ้งเตือน)")
async def setlog(interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None):
    g = gdata(interaction.guild_id)
    if channel is None:
        g["log_channel"] = None
        save_data()
        return await interaction.response.send_message("🔕 ปิดการส่งแจ้งเตือนลงโทษไปยังห้อง Log แล้ว", ephemeral=True)
    g["log_channel"] = channel.id
    save_data()
    await interaction.response.send_message(
        f"✅ ตั้งค่าให้ส่งแจ้งเตือนคนทำผิดกฎและบทลงโทษทั้งหมดไปที่ {channel.mention} แล้ว",
        ephemeral=True,
    )


# ============================================================
#  2) รายชื่อแอดมินยกเว้น (บอทจะไม่ลงโทษคนเหล่านี้)
# ============================================================
@tree.command(name="addadmin", description="เพิ่มคนที่ไม่โดนบอทลงโทษ (เช่น ผู้ช่วยแอดมิน)")
@admin_only
@app_commands.describe(user="เลือกผู้ใช้ที่จะยกเว้น")
async def addadmin(interaction: discord.Interaction, user: discord.User):
    g = gdata(interaction.guild_id)
    if user.id in g["admins"]:
        return await interaction.response.send_message("⚠️ ผู้ใช้นี้อยู่ในรายชื่อแล้ว", ephemeral=True)
    g["admins"].append(user.id)
    save_data()
    await interaction.response.send_message(f"✅ เพิ่ม {user.mention} เป็นคนที่บอทยกเว้นแล้ว", ephemeral=True)


@tree.command(name="removeadmin", description="เอาชื่อออกจากรายชื่อคนที่บอทยกเว้น")
@admin_only
@app_commands.describe(user="เลือกผู้ใช้ที่จะเอาออก")
async def removeadmin(interaction: discord.Interaction, user: discord.User):
    g = gdata(interaction.guild_id)
    if user.id not in g["admins"]:
        return await interaction.response.send_message("⚠️ ผู้ใช้นี้ไม่ได้อยู่ในรายชื่อ", ephemeral=True)
    g["admins"].remove(user.id)
    save_data()
    await interaction.response.send_message(f"✅ ลบ {user.mention} ออกจากรายชื่อยกเว้นแล้ว", ephemeral=True)


@tree.command(name="listadmins", description="ดูรายชื่อคนที่บอทยกเว้นไม่ลงโทษ")
@admin_only
async def listadmins(interaction: discord.Interaction):
    g = gdata(interaction.guild_id)
    text = "\n".join(f"• <@{uid}> (`{uid}`)" for uid in g["admins"]) or "ยังไม่มีใครในรายชื่อ"
    emb = discord.Embed(title="🛡️ รายชื่อคนที่บอทยกเว้น", description=text, color=BLUE)
    emb.set_footer(text="เจ้าของเซิร์ฟเวอร์ถูกยกเว้นอัตโนมัติ")
    await interaction.response.send_message(embed=emb, ephemeral=True)


# ============================================================
#  3) กันสแปม (ปิดปากชั่วคราว) และคำสั่งปลดปิดปาก
# ============================================================
@tree.command(name="antispam", description="ตั้งค่ากันสแปม (ไม่กรอกอะไร = ดูค่าปัจจุบัน)")
@admin_only
@app_commands.describe(
    enabled="เปิดหรือปิดระบบกันสแปม",
    max_messages="พิมพ์รัวเกินกี่ข้อความถึงโดน",
    interval_seconds="นับการพิมพ์รัวภายในกี่วินาที",
    repeat_limit="พิมพ์ข้อความซ้ำกี่ครั้งถึงโดน (ภายใน 30 วินาที)",
    max_length="ข้อความยาวเกินกี่ตัวอักษรถึงโดน",
    timeout_minutes="โดนปิดปากชั่วคราวกี่นาที",
)
async def antispam(
    interaction: discord.Interaction,
    enabled: Optional[bool] = None,
    max_messages: Optional[app_commands.Range[int, 2, 50]] = None,
    interval_seconds: Optional[app_commands.Range[int, 1, 120]] = None,
    repeat_limit: Optional[app_commands.Range[int, 2, 20]] = None,
    max_length: Optional[app_commands.Range[int, 50, 4000]] = None,
    timeout_minutes: Optional[app_commands.Range[int, 1, 40320]] = None,
):
    s = gdata(interaction.guild_id)["antispam"]
    if enabled is not None:
        s["enabled"] = enabled
    if max_messages is not None:
        s["max_messages"] = max_messages
    if interval_seconds is not None:
        s["interval"] = interval_seconds
    if repeat_limit is not None:
        s["repeat_limit"] = repeat_limit
    if max_length is not None:
        s["max_length"] = max_length
    if timeout_minutes is not None:
        s["timeout_minutes"] = timeout_minutes
    save_data()
    emb = discord.Embed(title="🚫 ตั้งค่ากันสแปม (ปิดปากชั่วคราว)", color=BLUE)
    emb.add_field(name="สถานะ", value="🟢 เปิด" if s["enabled"] else "🔴 ปิด", inline=False)
    emb.add_field(name="พิมพ์รัว", value=f"เกิน {s['max_messages']} ข้อความ / {s['interval']} วิ", inline=False)
    emb.add_field(name="พิมพ์ซ้ำ", value=f"ซ้ำ {s['repeat_limit']} ครั้ง / 30 วิ", inline=False)
    emb.add_field(name="ข้อความยาวเกิน", value=f"เกิน {s['max_length']} ตัวอักษร", inline=False)
    emb.add_field(name="เวลาที่โดนปิดปาก", value=f"{s['timeout_minutes']} นาที (ปลดด้วย /untimeout)", inline=False)
    await interaction.response.send_message(embed=emb, ephemeral=True)


async def timed_out_member_autocomplete(interaction: discord.Interaction, current: str):
    guild = interaction.guild
    if not guild:
        return []
    now = datetime.now(timezone.utc)
    choices = []
    for m in guild.members:
        if m.timed_out_until and m.timed_out_until > now:
            rem = int((m.timed_out_until - now).total_seconds())
            label = f"{m.display_name} (@{m.name}) - เหลือ {fmt_remaining(rem)}"
            if current.lower() in label.lower() or current in str(m.id):
                choices.append(app_commands.Choice(name=label[:100], value=str(m.id)))
    return choices[:25]


@tree.command(name="untimeout", description="ปลดปิดปากคนที่โดนกันสแปมหรือโดน Timeout อยู่")
@admin_only
@app_commands.describe(member="เลือกคนที่กำลังโดนปิดปากอยู่")
@app_commands.autocomplete(member=timed_out_member_autocomplete)
async def untimeout(interaction: discord.Interaction, member: str):
    guild = interaction.guild
    if not guild or not member.strip().isdigit():
        return await interaction.response.send_message("❌ เลือกผู้ใช้ไม่ถูกต้อง", ephemeral=True)
    target = guild.get_member(int(member.strip()))
    if target is None:
        try:
            target = await guild.fetch_member(int(member.strip()))
        except discord.NotFound:
            return await interaction.response.send_message("⚠️ ไม่พบผู้ใช้นี้ในเซิร์ฟเวอร์", ephemeral=True)
    if target.top_role >= guild.me.top_role:
        return await interaction.response.send_message("❌ ยศของคนนี้สูงกว่าบอท ย้ายยศบอทขึ้นไปก่อน", ephemeral=True)
    try:
        await target.timeout(None, reason=f"ปลดปิดปากโดย {interaction.user}")
    except discord.Forbidden:
        return await interaction.response.send_message("❌ บอทไม่มีสิทธิ์ปลดปิดปากคนนี้", ephemeral=True)
    await send_mod_log(
        guild,
        title="🔊 ปลดปิดปาก (Untimeout)",
        color=discord.Color.green(),
        user=target,
        moderator=interaction.user,
        reason="แอดมินสั่งปลดปิดปากก่อนครบกำหนด",
    )
    await interaction.response.send_message(f"✅ ปลดปิดปาก {target.mention} แล้ว", ephemeral=True)


# ============================================================
#  4) คำต้องห้าม
# ============================================================
async def badword_autocomplete(interaction: discord.Interaction, current: str):
    words = gdata(interaction.guild_id)["badwords"]
    return [
        app_commands.Choice(name=w[:100], value=w[:100])
        for w in words
        if current.lower() in w.lower()
    ][:25]


@tree.command(name="addbadword", description="เพิ่มคำต้องห้าม (ใครพิมพ์จะโดนลบข้อความ)")
@admin_only
@app_commands.describe(word="คำที่ต้องการห้าม")
async def addbadword(interaction: discord.Interaction, word: app_commands.Range[str, 1, 100]):
    g = gdata(interaction.guild_id)
    word = word.strip()
    if any(w.lower() == word.lower() for w in g["badwords"]):
        return await interaction.response.send_message("⚠️ มีคำนี้อยู่แล้ว", ephemeral=True)
    g["badwords"].append(word)
    save_data()
    await interaction.response.send_message(f"✅ เพิ่มคำต้องห้าม: ||{word}|| แล้ว", ephemeral=True)


@tree.command(name="removebadword", description="ลบคำต้องห้ามออก")
@admin_only
@app_commands.describe(word="เลือกคำที่ต้องการลบ")
@app_commands.autocomplete(word=badword_autocomplete)
async def removebadword(interaction: discord.Interaction, word: str):
    g = gdata(interaction.guild_id)
    found = next((w for w in g["badwords"] if w.lower() == word.lower()), None)
    if not found:
        return await interaction.response.send_message("⚠️ ไม่พบคำนี้ในรายการ", ephemeral=True)
    g["badwords"].remove(found)
    save_data()
    left = ", ".join(f"||{w}||" for w in g["badwords"]) or "ไม่มีแล้ว"
    await interaction.response.send_message(f"✅ ลบ ||{found}|| แล้ว\nคำที่เหลือ: {left}", ephemeral=True)


@tree.command(name="listbadwords", description="ดูคำต้องห้ามทั้งหมดที่ตั้งไว้")
@admin_only
async def listbadwords(interaction: discord.Interaction):
    g = gdata(interaction.guild_id)
    text = "\n".join(f"• ||{w}||" for w in g["badwords"]) or "ยังไม่มีคำต้องห้าม"
    await interaction.response.send_message(
        embed=discord.Embed(title="🤬 รายการคำต้องห้าม", description=text, color=BLUE), ephemeral=True
    )


# ============================================================
#  5) บล็อกลิงก์
# ============================================================
INVITE_RE = re.compile(r"(discord\.gg|discord(?:app)?\.com/invite|dsc\.gg|discord\.me)/[\w-]+", re.I)
URL_RE = re.compile(r"(https?://\S+|www\.\S+)", re.I)


@tree.command(name="blocklink", description="เปิดหรือปิดการบล็อกลิงก์ในแชท")
@admin_only
@app_commands.describe(type="เลือกว่าจะบล็อกลิงก์แบบไหน", state="เลือกเปิดหรือปิด")
@app_commands.choices(
    type=[
        app_commands.Choice(name="ลิงก์ชวนเข้าดิสคอร์ด", value="invite"),
        app_commands.Choice(name="ลิงก์ทุกชนิด", value="all"),
    ],
    state=[
        app_commands.Choice(name="เปิด", value="on"),
        app_commands.Choice(name="ปิด", value="off"),
    ],
)
async def blocklink(interaction: discord.Interaction, type: app_commands.Choice[str], state: app_commands.Choice[str]):
    g = gdata(interaction.guild_id)
    g["linkblock"][type.value] = state.value == "on"
    save_data()
    lb = g["linkblock"]
    emb = discord.Embed(title="🔗 สถานะบล็อกลิงก์", color=BLUE)
    emb.add_field(name="ลิงก์ชวนเข้าดิสคอร์ด", value="🟢 เปิด" if lb["invite"] else "🔴 ปิด")
    emb.add_field(name="ลิงก์ทุกชนิด", value="🟢 เปิด" if lb["all"] else "🔴 ปิด")
    await interaction.response.send_message(embed=emb, ephemeral=True)


# ============================================================
#  6) แบนถาวร และปลดแบนถาวร
# ============================================================
@tree.command(name="ban", description="แบนคนออกจากเซิร์ฟเวอร์ถาวร")
@admin_only
@app_commands.describe(member="เลือกคนที่จะแบน", reason="เหตุผลที่แบน")
async def ban(interaction: discord.Interaction, member: discord.Member, reason: str = "ไม่ระบุเหตุผล"):
    problem = punish_check(interaction, member)
    if problem:
        return await interaction.response.send_message(problem, ephemeral=True)
    emb = discord.Embed(title="🔨 คุณถูกแบน", color=discord.Color.red())
    emb.add_field(name="เซิร์ฟเวอร์", value=interaction.guild.name, inline=False)
    emb.add_field(name="ระยะเวลา", value="ถาวร", inline=False)
    emb.add_field(name="เหตุผล", value=reason, inline=False)
    sent = await dm_user(member, emb)
    try:
        await interaction.guild.ban(member, reason=f"{reason} (โดย {interaction.user})", delete_message_days=0)
    except discord.Forbidden:
        return await interaction.response.send_message("❌ บอทไม่มีสิทธิ์แบนคนนี้", ephemeral=True)
    gdata(interaction.guild_id)["tempbans"].pop(str(member.id), None)
    save_data()
    await send_mod_log(
        interaction.guild,
        title="🔨 แบนถาวร (Ban)",
        color=discord.Color.red(),
        user=member,
        moderator=interaction.user,
        reason=reason,
    )
    await interaction.response.send_message(
        f"🔨 แบน {member} แล้ว\nเหตุผล: {reason}\n"
        + ("📩 ส่งข้อความแจ้งผู้ใช้แล้ว" if sent else "⚠️ ส่ง DM หาผู้ใช้ไม่ได้ (ปิด DM)"),
        ephemeral=True,
    )


@tree.command(name="unban", description="ปลดแบนคนด้วย User ID")
@admin_only
@app_commands.describe(user_id="ใส่เลข ID ของผู้ใช้ที่จะปลดแบน")
async def unban(interaction: discord.Interaction, user_id: str):
    if not user_id.strip().isdigit():
        return await interaction.response.send_message("❌ ID ต้องเป็นตัวเลขเท่านั้น", ephemeral=True)
    uid = int(user_id.strip())
    target_obj = discord.Object(id=uid)
    try:
        await interaction.guild.unban(target_obj, reason=f"ปลดแบนโดย {interaction.user}")
    except discord.NotFound:
        return await interaction.response.send_message("⚠️ ผู้ใช้นี้ไม่ได้ถูกแบนอยู่", ephemeral=True)
    except discord.Forbidden:
        return await interaction.response.send_message("❌ บอทไม่มีสิทธิ์ปลดแบน", ephemeral=True)
    gdata(interaction.guild_id)["tempbans"].pop(str(uid), None)
    save_data()
    await send_mod_log(
        interaction.guild,
        title="✅ ปลดแบน (Unban)",
        color=discord.Color.green(),
        user=target_obj,
        moderator=interaction.user,
        reason="แอดมินสั่งปลดแบน",
    )
    await interaction.response.send_message(f"✅ ปลดแบน <@{uid}> (`{uid}`) แล้ว", ephemeral=True)


# ============================================================
#  7) แบนแบบมีเวลา และปลดแบนแบบมีเวลา
# ============================================================
UNIT_SECONDS = {"m": 60, "h": 3600, "d": 86400}
UNIT_TEXT = {"m": "นาที", "h": "ชั่วโมง", "d": "วัน"}


@tree.command(name="tempban", description="แบนออกจากเซิร์ฟเวอร์แบบกำหนดเวลา (ครบเวลาแล้วปลดเอง)")
@admin_only
@app_commands.describe(member="เลือกคนที่จะแบน", amount="ใส่ตัวเลขระยะเวลา", unit="เลือกหน่วยเวลา", reason="เหตุผล")
@app_commands.choices(
    unit=[
        app_commands.Choice(name="นาที", value="m"),
        app_commands.Choice(name="ชั่วโมง", value="h"),
        app_commands.Choice(name="วัน", value="d"),
    ]
)
async def tempban(
    interaction: discord.Interaction,
    member: discord.Member,
    amount: app_commands.Range[int, 1, 365],
    unit: app_commands.Choice[str],
    reason: str = "ไม่ระบุเหตุผล",
):
    problem = punish_check(interaction, member)
    if problem:
        return await interaction.response.send_message(problem, ephemeral=True)
    secs = amount * UNIT_SECONDS[unit.value]
    if secs > 365 * 86400:
        return await interaction.response.send_message("❌ แบนได้สูงสุด 365 วัน", ephemeral=True)
    dur = f"{amount} {UNIT_TEXT[unit.value]}"
    expires = int(time.time() + secs)

    emb = discord.Embed(title="⏳ คุณถูกแบนชั่วคราว", color=discord.Color.orange())
    emb.add_field(name="เซิร์ฟเวอร์", value=interaction.guild.name, inline=False)
    emb.add_field(name="ระยะเวลา", value=dur, inline=False)
    emb.add_field(name="ปลดแบนเมื่อ", value=f"<t:{expires}:F> (<t:{expires}:R>)", inline=False)
    emb.add_field(name="เหตุผล", value=reason, inline=False)
    sent = await dm_user(member, emb)
    name = str(member)
    try:
        await interaction.guild.ban(member, reason=f"[{dur}] {reason} (โดย {interaction.user})", delete_message_days=0)
    except discord.Forbidden:
        return await interaction.response.send_message("❌ บอทไม่มีสิทธิ์แบนคนนี้", ephemeral=True)
    gdata(interaction.guild_id)["tempbans"][str(member.id)] = {"expires": expires, "name": name}
    save_data()
    await send_mod_log(
        interaction.guild,
        title="⏳ แบนชั่วคราว (Tempban)",
        color=discord.Color.orange(),
        user=member,
        moderator=interaction.user,
        reason=reason,
        extra=f"ระยะเวลา: {dur} (ปลดแบน <t:{expires}:R>)",
    )
    await interaction.response.send_message(
        f"⏳ แบน {name} เป็นเวลา {dur} แล้ว (ปลดแบน <t:{expires}:R>)\nเหตุผล: {reason}\n"
        + ("📩 ส่งข้อความแจ้งผู้ใช้แล้ว" if sent else "⚠️ ส่ง DM หาผู้ใช้ไม่ได้ (ปิด DM)"),
        ephemeral=True,
    )


async def tempban_autocomplete(interaction: discord.Interaction, current: str):
    tb = gdata(interaction.guild_id)["tempbans"]
    out = []
    for uid, rec in tb.items():
        label = f"{rec['name']} (เหลือ {fmt_remaining(rec['expires'] - time.time())})"
        if current.lower() in label.lower() or current in uid:
            out.append(app_commands.Choice(name=label[:100], value=uid))
    return out[:25]


@tree.command(name="untempban", description="ปลดคนที่โดนแบนแบบมีเวลาออกจากเซิร์ฟเวอร์ก่อนครบกำหนด")
@admin_only
@app_commands.describe(user="เลือกคนที่กำลังโดนแบนแบบมีเวลา")
@app_commands.autocomplete(user=tempban_autocomplete)
async def untempban(interaction: discord.Interaction, user: str):
    g = gdata(interaction.guild_id)
    rec = g["tempbans"].get(user)
    if not rec:
        return await interaction.response.send_message("⚠️ ไม่พบผู้ใช้นี้ในรายการแบนแบบมีเวลา", ephemeral=True)
    target_obj = discord.Object(id=int(user))
    try:
        await interaction.guild.unban(target_obj, reason=f"ยกเลิกแบนชั่วคราวโดย {interaction.user}")
    except discord.NotFound:
        pass
    except discord.Forbidden:
        return await interaction.response.send_message("❌ บอทไม่มีสิทธิ์ปลดแบน", ephemeral=True)
    g["tempbans"].pop(user, None)
    save_data()
    await send_mod_log(
        interaction.guild,
        title="✅ ปลดแบนชั่วคราวก่อนกำหนด (Untempban)",
        color=discord.Color.green(),
        user=target_obj,
        moderator=interaction.user,
        reason=f"ปลดแบน {rec['name']} ก่อนครบเวลา",
    )
    await interaction.response.send_message(f"✅ ปลดแบน {rec['name']} แล้ว", ephemeral=True)


@tasks.loop(seconds=30)
async def tempban_loop():
    now = time.time()
    changed = False
    for gid, g in list(DATA.items()):
        guild = bot.get_guild(int(gid))
        if not guild:
            continue
        for uid, rec in list((g.get("tempbans") or {}).items()):
            if rec["expires"] <= now:
                target_obj = discord.Object(id=int(uid))
                try:
                    await guild.unban(target_obj, reason="หมดเวลาแบน")
                except discord.NotFound:
                    pass
                except (discord.Forbidden, discord.HTTPException):
                    continue
                g["tempbans"].pop(uid, None)
                changed = True
                await send_mod_log(
                    guild,
                    title="⏰ หมดเวลาแบนชั่วคราว (ปลดแบนอัตโนมัติ)",
                    color=discord.Color.green(),
                    user=target_obj,
                    reason=f"ครบกำหนดเวลาแบนของ {rec['name']}",
                )
    if changed:
        save_data()


@tempban_loop.before_loop
async def _before_tempban():
    await bot.wait_until_ready()


# ============================================================
#  8) ระบบกดอิโมจิรับยศ (/กดอิโมจิรับยศ สร้าง / เพิ่ม / ลบ / เปลี่ยนรูป)
# ============================================================
try:
    with open(RR_DATA_FILE, "r", encoding="utf-8") as _f:
        RR_DB = json.load(_f)
except Exception:
    RR_DB = {}


def save_rr_db():
    tmp = RR_DATA_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(RR_DB, f, ensure_ascii=False, indent=2)
    os.replace(tmp, RR_DATA_FILE)


def rr_panels_of(guild_id: int) -> dict:
    return RR_DB.setdefault(str(guild_id), {})


def rr_find_panel(guild_id: int, key: str):
    """หาหัวข้อจากไอดีข้อความ หรือ ชื่อหัวข้อ -> (message_id, panel) หรือ (None, None)"""
    d = rr_panels_of(guild_id)
    key = (key or "").strip()
    if key in d:
        return key, d[key]
    for mid, p in d.items():
        if p["title"].strip().lower() == key.lower():
            return mid, p
    return None, None


def ekey(e) -> str:
    """ทำให้อิโมจิเทียบกันได้ (ทั้งอิโมจิปกติ และอิโมจิของเซิร์ฟเวอร์)"""
    if isinstance(e, (discord.PartialEmoji, discord.Emoji)):
        return str(e.id) if e.id else (e.name or "").replace("\ufe0f", "")
    s = str(e).strip()
    if s.startswith("<"):
        return s.strip("<>").split(":")[-1]
    return s.replace("\ufe0f", "")


def rr_build_embed(p: dict) -> discord.Embed:
    lines = []
    for r in p["roles"]:
        line = f"{r['emoji']}  ➜  <@&{r['role_id']}>"
        if r.get("detail"):
            line += f"  —  {r['detail']}"
        lines.append(line)
    emb = discord.Embed(
        title=p["title"],
        description="\n\n".join(lines) if lines else "*ยังไม่มียศในหัวข้อนี้*",
        color=BLUE,
    )
    if p.get("image_name"):
        emb.set_image(url=f"attachment://{p['image_name']}")
    emb.set_footer(text="กดอิโมจิด้านล่างเพื่อรับยศ • กดซ้ำเพื่อเอาออก")
    return emb


def role_problem(guild: discord.Guild, role: discord.Role) -> Optional[str]:
    if role.is_default() or role.managed:
        return "❌ ใช้ยศนี้ไม่ได้ (ยศ @everyone หรือยศของบอท/ระบบ)"
    if role >= guild.me.top_role:
        return "❌ ยศนี้สูงกว่าหรือเท่ากับยศของบอท ย้ายยศบอทขึ้นไปให้สูงกว่าก่อน"
    return None


async def rr_fetch_panel_message(guild: discord.Guild, p: dict) -> Optional[discord.Message]:
    ch = guild.get_channel_or_thread(int(p["channel_id"]))
    if ch is None:
        return None
    try:
        return await ch.fetch_message(int(p["message_id"]))
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        return None


def rr_new_image_name(att: discord.Attachment) -> str:
    ext = os.path.splitext(att.filename)[1].lower() or ".png"
    return f"panel_{int(time.time())}{ext}"


def is_image(att: Optional[discord.Attachment]) -> bool:
    return att is None or (att.content_type or "").startswith("image/")


async def rr_panel_autocomplete(interaction: discord.Interaction, current: str):
    out = []
    for mid, p in rr_panels_of(interaction.guild_id).items():
        label = f"{p['title']} (ID ...{mid[-6:]})"
        if current.lower() in label.lower() or current in mid:
            out.append(app_commands.Choice(name=label[:100], value=mid))
    return out[:25]


async def rr_emoji_autocomplete(interaction: discord.Interaction, current: str):
    key = getattr(interaction.namespace, "หัวข้อ", None)
    _, p = rr_find_panel(interaction.guild_id, key or "")
    if not p:
        return []
    out = []
    for r in p["roles"]:
        role = interaction.guild.get_role(int(r["role_id"]))
        label = f"{r['emoji']}  {role.name if role else r['role_id']}"
        if current.lower() in label.lower():
            out.append(app_commands.Choice(name=label[:100], value=r["emoji"][:100]))
    return out[:25]


@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
class ReactionRole(commands.GroupCog, group_name="กดอิโมจิรับยศ", group_description="ระบบกดอิโมจิรับยศ"):
    def __init__(self, bot_instance: commands.Bot):
        self.bot = bot_instance

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not interaction.user.guild_permissions.administrator:
            raise app_commands.MissingPermissions(["administrator"])
        return True

    @app_commands.command(name="สร้าง", description="สร้างระบบกดอิโมจิรับยศ")
    @app_commands.rename(
        title="หัวข้อ", emoji="อิโมจิ", role="ยศ", detail="รายละเอียด", image="รูปภาพ"
    )
    @app_commands.describe(
        title="โปรดระบุชื่อหัวข้อของระบบกดอิโมจิรับยศนี้",
        emoji="โปรดระบุอิโมจิที่ต้องการให้กด",
        role="โปรดระบุยศที่ต้องการให้ (เมื่อกดอิโมจิ)",
        detail="รายละเอียดของยศนี้ว่าเอาไว้ทำอะไร (ต่อท้ายยศ • ไม่ใส่ก็ได้)",
        image="รูปที่ต้องการแนบ ใส่ได้รูปเดียวเท่านั้น (ไม่ต้องใส่ก็ได้)",
    )
    async def create(
        self,
        interaction: discord.Interaction,
        title: app_commands.Range[str, 1, 200],
        emoji: str,
        role: discord.Role,
        detail: Optional[app_commands.Range[str, 1, 300]] = None,
        image: Optional[discord.Attachment] = None,
    ):
        prob = role_problem(interaction.guild, role)
        if prob:
            return await interaction.response.send_message(prob, ephemeral=True)
        if not is_image(image):
            return await interaction.response.send_message("❌ ไฟล์ที่แนบต้องเป็นรูปภาพเท่านั้น", ephemeral=True)

        await interaction.response.defer(ephemeral=True)
        p = {
            "title": title,
            "channel_id": interaction.channel_id,
            "message_id": 0,
            "image_name": None,
            "roles": [
                {
                    "emoji": emoji.strip(),
                    "role_id": role.id,
                    "detail": (detail or "").replace("\\n", " ").strip(),
                }
            ],
        }
        kwargs = {}
        if image:
            p["image_name"] = rr_new_image_name(image)
            kwargs["file"] = await image.to_file(filename=p["image_name"])
        try:
            msg = await interaction.channel.send(embed=rr_build_embed(p), **kwargs)
        except discord.Forbidden:
            return await interaction.followup.send("❌ บอทส่งข้อความ/แนบไฟล์ในห้องนี้ไม่ได้", ephemeral=True)
        try:
            await msg.add_reaction(emoji.strip())
        except discord.HTTPException:
            await msg.delete()
            return await interaction.followup.send(
                "❌ ใช้อิโมจินี้ไม่ได้ (ถ้าเป็นอิโมจิเซิร์ฟเวอร์ บอทต้องอยู่ในเซิร์ฟเวอร์นั้นด้วย)", ephemeral=True
            )
        p["message_id"] = msg.id
        rr_panels_of(interaction.guild_id)[str(msg.id)] = p
        save_rr_db()
        await interaction.followup.send(
            f"✅ สร้างระบบกดอิโมจิรับยศ **{title}** แล้ว\n"
            f"ไอดีข้อความ: `{msg.id}`\nใช้ `/กดอิโมจิรับยศ เพิ่ม` เพื่อเพิ่มยศอื่นๆ ได้เลย",
            ephemeral=True,
        )

    @app_commands.command(name="เพิ่ม", description="เพิ่มยศเข้าระบบกดอิโมจิรับยศ (ใช้ซ้ำเพื่อเพิ่มหลายยศ)")
    @app_commands.rename(title="หัวข้อ", emoji="อิโมจิ", role="ยศ", detail="รายละเอียด")
    @app_commands.describe(
        title="โปรดระบุชื่อหัวข้อของระบบกดอิโมจิรับยศนี้",
        emoji="โปรดระบุอิโมจิที่ต้องการให้กด",
        role="โปรดระบุยศที่ต้องการให้ (เมื่อกดอิโมจิ)",
        detail="รายละเอียดของยศนี้ว่าเอาไว้ทำอะไร (ต่อท้ายยศ • ไม่ใส่ก็ได้)",
    )
    @app_commands.autocomplete(title=rr_panel_autocomplete)
    async def add(
        self,
        interaction: discord.Interaction,
        title: str,
        emoji: str,
        role: discord.Role,
        detail: Optional[app_commands.Range[str, 1, 300]] = None,
    ):
        mid, p = rr_find_panel(interaction.guild_id, title)
        if not p:
            return await interaction.response.send_message("⚠️ ไม่พบหัวข้อนี้ (เลือกจากรายการ หรือใส่ไอดีข้อความ)", ephemeral=True)
        prob = role_problem(interaction.guild, role)
        if prob:
            return await interaction.response.send_message(prob, ephemeral=True)
        if len(p["roles"]) >= MAX_ROLES:
            return await interaction.response.send_message(f"❌ หัวข้อหนึ่งใส่ได้สูงสุด {MAX_ROLES} ยศ", ephemeral=True)
        if any(ekey(r["emoji"]) == ekey(emoji) for r in p["roles"]):
            return await interaction.response.send_message("⚠️ อิโมจินี้ถูกใช้ในหัวข้อนี้แล้ว", ephemeral=True)
        if any(int(r["role_id"]) == role.id for r in p["roles"]):
            return await interaction.response.send_message("⚠️ ยศนี้อยู่ในหัวข้อนี้แล้ว", ephemeral=True)

        await interaction.response.defer(ephemeral=True)
        msg = await rr_fetch_panel_message(interaction.guild, p)
        if msg is None:
            return await interaction.followup.send("❌ หาข้อความของหัวข้อนี้ไม่เจอ (อาจถูกลบไปแล้ว)", ephemeral=True)
        try:
            await msg.add_reaction(emoji.strip())
        except discord.HTTPException:
            return await interaction.followup.send("❌ ใช้อิโมจินี้ไม่ได้", ephemeral=True)
        p["roles"].append(
            {
                "emoji": emoji.strip(),
                "role_id": role.id,
                "detail": (detail or "").replace("\\n", " ").strip(),
            }
        )
        save_rr_db()
        await msg.edit(embed=rr_build_embed(p))
        await interaction.followup.send(
            f"✅ เพิ่ม {emoji.strip()} ➜ {role.mention} ลงในหัวข้อ **{p['title']}** แล้ว "
            f"({len(p['roles'])}/{MAX_ROLES})",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @app_commands.command(name="ลบ", description="ลบยศ (อิโมจิ) ออกจากระบบกดอิโมจิรับยศ")
    @app_commands.rename(title="หัวข้อ", emoji="อิโมจิ")
    @app_commands.describe(
        title="โปรดระบุชื่อหัวข้อ หรือไอดีข้อความของระบบกดอิโมจิรับยศนี้",
        emoji="โปรดระบุอิโมจิที่ต้องการลบออก",
    )
    @app_commands.autocomplete(title=rr_panel_autocomplete, emoji=rr_emoji_autocomplete)
    async def remove(self, interaction: discord.Interaction, title: str, emoji: str):
        mid, p = rr_find_panel(interaction.guild_id, title)
        if not p:
            return await interaction.response.send_message("⚠️ ไม่พบหัวข้อนี้ (ใส่ชื่อหัวข้อ หรือไอดีข้อความให้ถูกต้อง)", ephemeral=True)
        entry = next((r for r in p["roles"] if ekey(r["emoji"]) == ekey(emoji)), None)
        if not entry:
            return await interaction.response.send_message("⚠️ ไม่พบอิโมจินี้ในหัวข้อ", ephemeral=True)

        await interaction.response.defer(ephemeral=True)
        p["roles"].remove(entry)
        save_rr_db()
        msg = await rr_fetch_panel_message(interaction.guild, p)
        if msg:
            try:
                await msg.edit(embed=rr_build_embed(p))
                await msg.clear_reaction(entry["emoji"])
            except discord.HTTPException:
                pass
        await interaction.followup.send(
            f"✅ ลบ {entry['emoji']} ➜ <@&{entry['role_id']}> ออกจากหัวข้อ **{p['title']}** แล้ว",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @app_commands.command(name="เปลี่ยนรูป", description="เปลี่ยนรูปภาพของระบบกดอิโมจิรับยศ")
    @app_commands.rename(title="หัวข้อ", new_image="รูปภาพใหม่")
    @app_commands.describe(
        title="โปรดระบุชื่อหัวข้อ หรือไอดีข้อความของระบบกดอิโมจิรับยศนี้",
        new_image="รูปภาพใหม่ที่ต้องการ (ใส่ได้รูปเดียว)",
    )
    @app_commands.autocomplete(title=rr_panel_autocomplete)
    async def change_image(self, interaction: discord.Interaction, title: str, new_image: discord.Attachment):
        mid, p = rr_find_panel(interaction.guild_id, title)
        if not p:
            return await interaction.response.send_message("⚠️ ไม่พบหัวข้อนี้", ephemeral=True)
        if not is_image(new_image):
            return await interaction.response.send_message("❌ ไฟล์ที่แนบต้องเป็นรูปภาพเท่านั้น", ephemeral=True)

        await interaction.response.defer(ephemeral=True)
        msg = await rr_fetch_panel_message(interaction.guild, p)
        if msg is None:
            return await interaction.followup.send("❌ หาข้อความของหัวข้อนี้ไม่เจอ (อาจถูกลบไปแล้ว)", ephemeral=True)
        name = rr_new_image_name(new_image)
        file = await new_image.to_file(filename=name)
        old = p.get("image_name")
        p["image_name"] = name
        try:
            await msg.edit(embed=rr_build_embed(p), attachments=[file])
        except discord.HTTPException:
            p["image_name"] = old
            return await interaction.followup.send("❌ เปลี่ยนรูปไม่สำเร็จ", ephemeral=True)
        save_rr_db()
        await interaction.followup.send(f"✅ เปลี่ยนรูปของหัวข้อ **{p['title']}** แล้ว", ephemeral=True)

    def _lookup(self, guild_id, message_id, emoji):
        p = rr_panels_of(guild_id).get(str(message_id))
        if not p:
            return None
        k = ekey(emoji)
        entry = next((r for r in p["roles"] if ekey(r["emoji"]) == k), None)
        guild = self.bot.get_guild(guild_id)
        if not entry or not guild:
            return None
        return guild, guild.get_role(int(entry["role_id"]))

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        if payload.guild_id is None or payload.user_id == self.bot.user.id:
            return
        found = self._lookup(payload.guild_id, payload.message_id, payload.emoji)
        if not found:
            return
        guild, role = found
        member = payload.member or guild.get_member(payload.user_id)
        if member and role and not member.bot:
            try:
                await member.add_roles(role, reason="รับยศด้วยอิโมจิ")
            except discord.HTTPException:
                pass

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent):
        if payload.guild_id is None or payload.user_id == self.bot.user.id:
            return
        found = self._lookup(payload.guild_id, payload.message_id, payload.emoji)
        if not found:
            return
        guild, role = found
        member = guild.get_member(payload.user_id)
        if member and role:
            try:
                await member.remove_roles(role, reason="เอายศออกด้วยอิโมจิ")
            except discord.HTTPException:
                pass

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent):
        if payload.guild_id is None:
            return
        if rr_panels_of(payload.guild_id).pop(str(payload.message_id), None) is not None:
            save_rr_db()


# ============================================================
#  9) ระบบประกาศ  (/announce)
# ============================================================
def build_announce_embed(user: discord.abc.User, title: str, message: str) -> discord.Embed:
    body = message.replace("\\n", "\n")  # พิมพ์ \n เพื่อขึ้นบรรทัดใหม่ (ขนาดตัวอักษรปกติ)
    emb = discord.Embed(
        title=f"📢 {title}",
        description=body[:4096],
        color=BLUE,
        timestamp=datetime.now(timezone.utc),
    )
    avatar_url = getattr(getattr(user, "display_avatar", None), "url", None)
    if avatar_url:
        emb.set_footer(text=f"ประกาศโดย {user.display_name}", icon_url=avatar_url)
    else:
        emb.set_footer(text=f"ประกาศโดย {user.display_name}")
    return emb


def build_mention(role: Optional[discord.Role]) -> Optional[str]:
    if not role:
        return None
    return "@everyone" if role.is_default() else role.mention


async def deliver_announce(
    channel: discord.abc.Messageable,
    content: Optional[str],
    embed: discord.Embed,
    image: Optional[discord.Attachment],
):
    kwargs = {
        "content": content,
        "embed": embed,
        "allowed_mentions": discord.AllowedMentions(everyone=True, roles=True),
    }
    if image:
        f = await image.to_file()
        embed.set_image(url=f"attachment://{f.filename}")
        kwargs["file"] = f
    return await channel.send(**kwargs)


class ConfirmAnnounce(discord.ui.View):
    def __init__(
        self,
        author_id: int,
        channel: discord.abc.Messageable,
        content: Optional[str],
        title: str,
        message: str,
        image: Optional[discord.Attachment],
    ):
        super().__init__(timeout=300)
        self.author_id = author_id
        self.channel = channel
        self.content = content
        self.title = title
        self.message = message
        self.image = image

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("❌ ปุ่มนี้ไม่ใช่ของคุณ", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="ส่งประกาศ", emoji="📢", style=discord.ButtonStyle.success)
    async def send(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        emb = build_announce_embed(interaction.user, self.title, self.message)
        try:
            await deliver_announce(self.channel, self.content, emb, self.image)
        except discord.Forbidden:
            return await interaction.edit_original_response(
                content="❌ บอทไม่มีสิทธิ์ส่งข้อความในห้องนั้น", embed=None, view=None, attachments=[]
            )
        self.stop()
        ch_label = getattr(self.channel, "mention", "ห้องที่เลือก")
        await interaction.edit_original_response(
            content=f"✅ ส่งประกาศไปที่ {ch_label} แล้ว", embed=None, view=None, attachments=[]
        )

    @discord.ui.button(label="ยกเลิก", emoji="✖️", style=discord.ButtonStyle.danger)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(
            content="🚫 ยกเลิกประกาศแล้ว", embed=None, view=None, attachments=[]
        )


@tree.command(name="announce", description="ส่งประกาศ เลือกยศ แนบรูปได้ และดูตัวอย่างก่อนส่งเสมอ")
@admin_only
@app_commands.describe(
    title="หัวข้อประกาศ (แสดงตัวใหญ่ด้านบน • ไม่ใส่ = ประกาศ)",
    message="รายละเอียดข้อความประกาศ (ขนาดปกติ • พิมพ์ \\n เพื่อขึ้นบรรทัดใหม่)",
    role="เลือกยศในเซิร์ฟที่ต้องการแท็ก (ไม่ใส่ก็ได้)",
    image="รูปที่ต้องการประกาศ ใส่ได้รูปเดียวเท่านั้น (ไม่ต้องใส่ก็ได้)",
    channel="ห้องที่จะส่งประกาศ (ไม่ใส่ = ห้องนี้)",
)
async def announce(
    interaction: discord.Interaction,
    message: app_commands.Range[str, 1, 3500],
    title: Optional[app_commands.Range[str, 1, 200]] = None,
    role: Optional[discord.Role] = None,
    image: Optional[discord.Attachment] = None,
    channel: Optional[discord.TextChannel] = None,
):
    if image and not (image.content_type or "").startswith("image/"):
        return await interaction.response.send_message("❌ ไฟล์ที่แนบต้องเป็นรูปภาพเท่านั้น", ephemeral=True)

    target_channel = channel or interaction.channel
    if target_channel is None:
        return await interaction.response.send_message("❌ ไม่พบห้องที่จะส่งประกาศ", ephemeral=True)

    content = build_mention(role)
    final_title = title or "ประกาศ"

    await interaction.response.defer(ephemeral=True)
    preview_emb = build_announce_embed(interaction.user, final_title, message)
    kwargs = {}
    if image:
        f = await image.to_file()
        preview_emb.set_image(url=f"attachment://{f.filename}")
        kwargs["file"] = f

    view = ConfirmAnnounce(
        author_id=interaction.user.id,
        channel=target_channel,
        content=content,
        title=final_title,
        message=message,
        image=image,
    )
    await interaction.followup.send(
        f"👀 **ตัวอย่างประกาศ** → ส่งไปที่ {target_channel.mention} | แท็ก: {content or 'ไม่แท็กใคร'}\n"
        "กดปุ่มด้านล่างเพื่อยืนยัน",
        embed=preview_emb,
        view=view,
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
        **kwargs,
    )

# ============================================================
#  10) ระบบแจ้งเตือนไลฟ์ TikTok (/tiktok_add /tiktok_remove /tiktok_list /tiktok_test)
# ============================================================
TIKTOK_USER_RE = re.compile(r"(?:tiktok\.com/@)?([a-zA-Z0-9._]{2,24})")
DEFAULT_LIVE_BANNER = ""  # ใส่ URL รูปแบนเนอร์สำรองได้ถ้าต้องการ (เว้นว่าง = ใช้รูปจาก TikTok)

GAME_KEYWORDS = {
    "Minecraft": ["minecraft", "smp", "hardcore", "bedwars", "skyblock", "มายคราฟ"],
    "VALORANT": ["valorant", "วาโล", "val"],
    "Roblox": ["roblox", "blox fruits", "โรบอกซ์"],
    "Free Fire": ["free fire", "ff", "ฟีฟาย"],
}


def parse_tiktok_username(raw: str) -> Optional[str]:
    s = (raw or "").strip().split("?")[0].rstrip("/")
    if s.endswith("/live"):
        s = s[:-5]
    if "tiktok.com/@" in s:
        part = s.split("tiktok.com/@", 1)[1].split("/")[0]
        return part.lower() if re.fullmatch(r"[a-zA-Z0-9._]{2,24}", part) else None
    s = s.lstrip("@")
    return s.lower() if re.fullmatch(r"[a-zA-Z0-9._]{2,24}", s) else None


def guess_game_from_title(title: str) -> str:
    low = (title or "").lower()
    for game, keys in GAME_KEYWORDS.items():
        if any(k in low for k in keys):
            return game
    return "ไม่ระบุ"


def _sync_check_tiktok_live(username: str) -> tuple[bool, str, str]:
    """คืนค่า (กำลังไลฟ์อยู่ไหม, หัวข้อไลฟ์, ลิงก์รูปปก)"""
    url = f"https://www.tiktok.com/@{username}/live"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "th-TH,th;q=0.9,en;q=0.8",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            html = resp.read().decode("utf-8", errors="ignore")
    except Exception:
        return False, "", ""

    is_live = False
    m_status = re.search(r'"status"\s*:\s*(\d+)', html)
    m_room = re.search(r'"roomId"\s*:\s*"(\d+)"', html)
    if m_room and m_status and m_status.group(1) == "2":
        is_live = True
    elif '"liveRoomUserInfo"' in html and '"status":2' in html.replace(" ", ""):
        is_live = True

    if not is_live:
        return False, "", ""

    title = ""
    m_title = re.search(r'"title"\s*:\s*"([^"\\]*(?:\\.[^"\\]*)*)"', html)
    if m_title:
        try:
            decoded = json.loads(f'"{m_title.group(1)}"').strip()
            if decoded and decoded.lower() != "live":
                title = decoded[:200]
        except Exception:
            pass

    thumb = ""
    m_og = re.search(r'<meta[^>]+property="og:image"[^>]+content="([^"]+)"', html)
    if m_og:
        thumb = m_og.group(1).replace("&amp;", "&")

    return True, title, thumb


class TikTokWatchView(discord.ui.View):
    def __init__(self, live_url: str):
        super().__init__(timeout=None)
        self.add_item(discord.ui.Button(label="ดูไลฟ์สด", url=live_url, style=discord.ButtonStyle.link))


def build_tiktok_live_embed(
    username: str,
    title: str = "",
    thumb: str = "",
    started_at: Optional[int] = None,
    is_test: bool = False,
) -> discord.Embed:
    live_url = f"https://www.tiktok.com/@{username}/live"
    ts = started_at or int(time.time())
    game_guess = guess_game_from_title(title)

    lines = ["เข้าไปกดติดตามและรับชมได้เลยตอนนี้"]
    if title:
        lines.append(f"**หัวข้อ:** {title}")

    emb = discord.Embed(
        title=f"🔴 {username} กำลังไลฟ์สดอยู่นะ!",
        description="\n".join(lines),
        url=live_url,
        color=discord.Color.from_rgb(255, 94, 26),
        timestamp=datetime.fromtimestamp(ts, tz=timezone.utc),
    )
    emb.add_field(name="ช่อง TikTok", value=f"@{username}", inline=True)
    emb.add_field(name="เกม (เดาจากหัวข้อ)", value=game_guess, inline=True)
    emb.add_field(name="เริ่มไลฟ์", value=f"<t:{ts}:t> (<t:{ts}:R>)", inline=False)

    banner = thumb or DEFAULT_LIVE_BANNER
    if banner:
        emb.set_image(url=banner)
    emb.set_footer(text="LIVE NOTIFY • ทดสอบแจ้งเตือน" if is_test else "LIVE NOTIFY • TikTok Live")
    return emb


async def tiktok_channel_autocomplete(interaction: discord.Interaction, current: str):
    items = gdata(interaction.guild_id)["tiktok_lives"]
    out = []
    for uname, info in items.items():
        ch = interaction.guild.get_channel(int(info["channel_id"]))
        ch_name = f"#{ch.name}" if ch else "ไม่พบห้อง"
        label = f"@{uname} ({ch_name})"
        if current.lower() in label.lower():
            out.append(app_commands.Choice(name=label[:100], value=uname))
    return out[:25]


@tree.command(name="tiktok_add", description="ตั้งค่าช่อง TikTok เพื่อแจ้งเตือนในห้องดิสคอร์ดเวลาไลฟ์สด")
@admin_only
@app_commands.describe(
    tiktok_link="ใส่ลิงก์ช่อง TikTok (เช่น https://www.tiktok.com/@name) หรือพิมพ์ @name",
    channel="เลือกห้องดิสคอร์ดที่จะให้ส่งแจ้งเตือนเวลาไลฟ์",
    role="เลือกยศที่ต้องการแท็กเวลาไลฟ์ (ไม่ใส่ = ไม่แท็กใคร)",
)
async def tiktok_add(
    interaction: discord.Interaction,
    tiktok_link: str,
    channel: discord.TextChannel,
    role: Optional[discord.Role] = None,
):
    uname = parse_tiktok_username(tiktok_link)
    if not uname:
        return await interaction.response.send_message(
            "❌ รูปแบบลิงก์หรือชื่อช่อง TikTok ไม่ถูกต้อง (ตัวอย่าง: `https://www.tiktok.com/@username` หรือ `@username`)",
            ephemeral=True,
        )
    g = gdata(interaction.guild_id)
    role_val = None
    if role:
        role_val = "everyone" if role.is_default() else role.id

    g["tiktok_lives"][uname] = {
        "channel_id": channel.id,
        "role_id": role_val,
        "is_live": False,
        "last_notified": 0,
    }
    save_data()
    tag_text = "@everyone" if role_val == "everyone" else (role.mention if role else "ไม่แท็กใคร")
    await interaction.response.send_message(
        f"✅ เพิ่มแจ้งเตือนไลฟ์ช่อง **@{uname}** แล้ว\n"
        f"• ลิงก์ช่อง: https://www.tiktok.com/@{uname}/live\n"
        f"• ห้องแจ้งเตือน: {channel.mention}\n"
        f"• ยศที่แท็ก: {tag_text}",
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


@tree.command(name="tiktok_remove", description="ลบช่อง TikTok ออกจากรายการแจ้งเตือนไลฟ์")
@admin_only
@app_commands.describe(channel_name="เลือกช่อง TikTok ที่ต้องการลบออก")
@app_commands.autocomplete(channel_name=tiktok_channel_autocomplete)
async def tiktok_remove(interaction: discord.Interaction, channel_name: str):
    uname = parse_tiktok_username(channel_name) or channel_name.strip().lower()
    g = gdata(interaction.guild_id)
    if uname not in g["tiktok_lives"]:
        return await interaction.response.send_message("⚠️ ไม่พบช่อง TikTok นี้ในรายการแจ้งเตือน", ephemeral=True)
    g["tiktok_lives"].pop(uname, None)
    save_data()
    await interaction.response.send_message(f"🗑️ ลบช่อง **@{uname}** ออกจากรายการแจ้งเตือนไลฟ์แล้ว", ephemeral=True)


@tree.command(name="tiktok_list", description="ดูรายชื่อช่อง TikTok ทั้งหมดที่ตั้งแจ้งเตือนไลฟ์ไว้")
@admin_only
async def tiktok_list(interaction: discord.Interaction):
    items = gdata(interaction.guild_id)["tiktok_lives"]
    if not items:
        return await interaction.response.send_message("ยังไม่มีช่อง TikTok ที่ตั้งแจ้งเตือนไว้", ephemeral=True)
    lines = []
    for uname, info in items.items():
        ch = interaction.guild.get_channel(int(info["channel_id"]))
        ch_text = ch.mention if ch else "⚠️ ไม่พบห้อง"
        rid = info.get("role_id")
        role_text = "@everyone" if rid == "everyone" else (f"<@&{rid}>" if rid else "ไม่แท็ก")
        status = "🔴 กำลังไลฟ์" if info.get("is_live") else "⚪ ออฟไลน์"
        lines.append(f"• **@{uname}** ({status}) → ห้อง {ch_text} | แท็ก: {role_text}")
    emb = discord.Embed(title="🎵 รายการแจ้งเตือนไลฟ์ TikTok", description="\n".join(lines)[:4096], color=BLUE)
    await interaction.response.send_message(embed=emb, ephemeral=True)


@tree.command(name="tiktok_test", description="กดทดลองส่งข้อความแจ้งเตือนไลฟ์ TikTok เข้าห้องที่ตั้งไว้")
@admin_only
@app_commands.describe(channel_name="เลือกช่อง TikTok ที่ต้องการทดลองส่งแจ้งเตือน")
@app_commands.autocomplete(channel_name=tiktok_channel_autocomplete)
async def tiktok_test(interaction: discord.Interaction, channel_name: str):
    uname = parse_tiktok_username(channel_name) or channel_name.strip().lower()
    items = gdata(interaction.guild_id)["tiktok_lives"]
    info = items.get(uname)
    if not info:
        return await interaction.response.send_message(
            "⚠️ ไม่พบช่องนี้ (กรุณาเพิ่มด้วย `/tiktok_add` ก่อนทดลอง)",
            ephemeral=True,
        )
    ch = interaction.guild.get_channel(int(info["channel_id"]))
    if not isinstance(ch, discord.TextChannel):
        return await interaction.response.send_message("❌ ไม่พบห้องแจ้งเตือนของช่องนี้ (ห้องอาจถูกลบไปแล้ว)", ephemeral=True)

    await interaction.response.defer(ephemeral=True)
    rid = info.get("role_id")
    mention = "@everyone" if rid == "everyone" else (f"<@&{rid}>" if rid else None)
    live_url = f"https://www.tiktok.com/@{uname}/live"
    emb = build_tiktok_live_embed(uname, title="ตัวอย่างหัวข้อไลฟ์", started_at=int(time.time()), is_test=True)
    try:
        await ch.send(
            content=mention,
            embed=emb,
            view=TikTokWatchView(live_url),
            allowed_mentions=discord.AllowedMentions(everyone=True, roles=True),
        )
    except discord.Forbidden:
        return await interaction.followup.send(f"❌ บอทไม่มีสิทธิ์ส่งข้อความในห้อง {ch.mention}", ephemeral=True)

    await interaction.followup.send(f"✅ ส่งตัวอย่างแจ้งเตือนไลฟ์ของ **@{uname}** ไปที่ {ch.mention} แล้ว", ephemeral=True)


@tasks.loop(seconds=90)
async def tiktok_live_loop():
    usernames = set()
    for g in list(DATA.values()):
        for uname in (g.get("tiktok_lives") or {}):
            usernames.add(uname)

    if not usernames:
        return

    results: dict[str, tuple[bool, str, str]] = {}
    for uname in usernames:
        results[uname] = await asyncio.to_thread(_sync_check_tiktok_live, uname)
        await asyncio.sleep(1.5)

    changed = False
    now = time.time()
    for gid, g in list(DATA.items()):
        guild = bot.get_guild(int(gid))
        if not guild:
            continue
        lives = g.get("tiktok_lives") or {}
        for uname, info in list(lives.items()):
            if uname not in results:
                continue
            is_live, title, thumb = results[uname]
            was_live = bool(info.get("is_live", False))

            if is_live and not was_live:
                if now - float(info.get("last_notified", 0)) >= 900:
                    ch = guild.get_channel(int(info["channel_id"]))
                    if isinstance(ch, discord.TextChannel):
                        rid = info.get("role_id")
                        mention = "@everyone" if rid == "everyone" else (f"<@&{rid}>" if rid else None)
                        live_url = f"https://www.tiktok.com/@{uname}/live"
                        started_ts = int(now)
                        emb = build_tiktok_live_embed(
                            uname,
                            title=title,
                            thumb=thumb,
                            started_at=started_ts,
                            is_test=False,
                        )
                        try:
                            await ch.send(
                                content=mention,
                                embed=emb,
                                view=TikTokWatchView(live_url),
                                allowed_mentions=discord.AllowedMentions(everyone=True, roles=True),
                            )
                            info["last_notified"] = now
                        except (discord.Forbidden, discord.HTTPException):
                            pass
                info["is_live"] = True
                changed = True
            elif not is_live and was_live:
                info["is_live"] = False
                changed = True

    if changed:
        save_data()


@tiktok_live_loop.before_loop
async def _before_tiktok_live():
    await bot.wait_until_ready()

# ============================================================
#  11) ตัวตรวจข้อความอัตโนมัติ (คำต้องห้าม / ลิงก์ / สแปม)
# ============================================================
history = defaultdict(lambda: deque(maxlen=60))


async def punish_spam(message: discord.Message, g: dict, why: str):
    s = g["antispam"]
    member = message.author
    key = (message.guild.id, member.id)
    history[key].clear()
    await safe_delete(message)
    try:
        await message.channel.purge(
            limit=30,
            check=lambda m: m.author.id == member.id,
            after=datetime.now(timezone.utc) - timedelta(seconds=30),
        )
    except (discord.Forbidden, discord.HTTPException):
        pass
    try:
        await member.timeout(timedelta(minutes=s["timeout_minutes"]), reason=f"กันสแปม: {why}")
        await notice(
            message.channel,
            f"🚫 {member.mention} โดนปิดปาก {s['timeout_minutes']} นาที เหตุผล: {why}",
            10,
        )
        await send_mod_log(
            message.guild,
            title="🚫 ระบบกันสแปมทำงาน (ปิดปากชั่วคราว)",
            color=discord.Color.orange(),
            user=member,
            reason=why,
            extra=f"ห้อง: {message.channel.mention} | ปิดปาก {s['timeout_minutes']} นาที (ปลดด้วย /untimeout)",
        )
    except (discord.Forbidden, discord.HTTPException):
        await notice(
            message.channel,
            f"⚠️ {member.mention} {why} (บอทไม่มีสิทธิ์ปิดปากคนนี้)",
            10,
        )


@bot.event
async def on_message(message: discord.Message):
    if message.guild is None or message.author.bot:
        return
    member = message.author
    if not isinstance(member, discord.Member) or is_exempt(member):
        return

    g = gdata(message.guild.id)
    content = message.content or ""
    low = content.lower()

    # --- ตรวจคำต้องห้าม ---
    for w in g["badwords"]:
        if w.lower() in low:
            await safe_delete(message)
            await notice(message.channel, f"⚠️ {member.mention} ข้อความของคุณมีคำต้องห้าม จึงถูกลบ")
            await send_mod_log(
                message.guild,
                title="🤬 ลบข้อความคำต้องห้าม",
                color=discord.Color.gold(),
                user=member,
                reason=f"พิมพ์คำต้องห้าม: ||{w}||",
                extra=f"ห้อง: {message.channel.mention} | ข้อความ: {content[:300]}",
            )
            return

    # --- ตรวจบล็อกลิงก์ ---
    lb = g["linkblock"]
    if lb["all"] and URL_RE.search(content):
        await safe_delete(message)
        await notice(message.channel, f"🔗 {member.mention} เซิร์ฟเวอร์นี้ห้ามส่งลิงก์")
        await send_mod_log(
            message.guild,
            title="🔗 ลบลิงก์ต้องห้าม",
            color=discord.Color.gold(),
            user=member,
            reason="ส่งลิงก์ในขณะที่เปิดบล็อกลิงก์ทุกชนิด",
            extra=f"ห้อง: {message.channel.mention} | ข้อความ: {content[:300]}",
        )
        return
    if lb["invite"] and INVITE_RE.search(content):
        await safe_delete(message)
        await notice(message.channel, f"🔗 {member.mention} ห้ามส่งลิงก์คำเชิญดิสคอร์ด")
        await send_mod_log(
            message.guild,
            title="🔗 ลบลิงก์คำเชิญดิสคอร์ด",
            color=discord.Color.gold(),
            user=member,
            reason="ส่งลิงก์ชวนเข้าดิสคอร์ดอื่น",
            extra=f"ห้อง: {message.channel.mention} | ข้อความ: {content[:300]}",
        )
        return

    # --- ตรวจกันสแปม ---
    s = g["antispam"]
    if not s["enabled"]:
        return
    if len(content) > s["max_length"]:
        await punish_spam(message, g, f"ข้อความยาวเกิน {s['max_length']} ตัวอักษร")
        return

    now = time.time()
    dq = history[(message.guild.id, member.id)]
    dq.append((now, content.strip().lower()))
    recent = [c for t, c in dq if now - t <= s["interval"]]
    if len(recent) > s["max_messages"]:
        await punish_spam(message, g, "ส่งข้อความรัวเกินไป")
        return
    if content.strip():
        same = sum(1 for t, c in dq if now - t <= 30 and c == content.strip().lower())
        if same >= s["repeat_limit"]:
            await punish_spam(message, g, "ส่งข้อความซ้ำๆ")
            return


@bot.event
async def on_ready():
    print(f"✅ บอทออนไลน์แล้ว: {bot.user} (ID: {bot.user.id})")
    await bot.change_presence(activity=discord.Game(name="WRAITH SMP 🛡️"))


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("❌ ไม่พบโทเคน: ตั้งค่า DISCORD_TOKEN ใน Environment Variable ของโฮสต์ (หรือไฟล์ .env) ก่อน")
    start_keep_alive()
    bot.run(TOKEN)