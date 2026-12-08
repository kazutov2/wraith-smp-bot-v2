# -*- coding: utf-8 -*-
"""
บอทดิสคอร์ดดูแลเซิร์ฟเวอร์ (รัน 24 ชม. บนโฮสต์ / GitHub)

ไฟล์ที่ต้องมีใน GitHub:
1. main.py          (ไฟล์นี้)
2. requirements.txt (เขียนข้างในว่า: discord.py>=2.3.2)

วิธีตั้งค่าบนเว็บโฮสต์ 24 ชม.:
- ตั้ง Environment Variable ชื่อ DISCORD_TOKEN แล้วใส่โทเคนบอท (ห้ามใส่โทเคนลงในโค้ดถ้าอัปขึ้น GitHub)
- ใน Discord Developer Portal -> แท็บ Bot เปิด 2 สวิตช์นี้:
  1) SERVER MEMBERS INTENT
  2) MESSAGE CONTENT INTENT
- ลากยศของบอทในเซิร์ฟเวอร์ให้อยู่สูงกว่ายศที่จะแจก และสูงกว่าคนที่จะลงโทษ
"""

import copy
import json
import os
import re
import threading
import time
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
BLUE = discord.Color.from_rgb(52, 152, 255)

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
    "panels": {},          # เก็บข้อมูลกล่องอิโมจิรับยศ
}

# เก็บค่าที่แอดมินพิมพ์/เลือกค้างไว้ในหน้าประกาศ (แยกตาม เซิร์ฟเวอร์ + คนใช้)
ANNOUNCE_DRAFTS: dict[tuple[int, int], dict] = {}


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
        await self.tree.sync()
        tempban_loop.start()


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
#  8) ระบบกดอิโมจิรับยศ (สร้าง / เพิ่มยศ / ลบยศ / ลบทั้งกล่องรับยศ)
# ============================================================
def ekey(e) -> str:
    if isinstance(e, (discord.PartialEmoji, discord.Emoji)):
        return str(e.id) if e.id else (e.name or "").replace("\ufe0f", "")
    s = str(e).strip()
    if s.startswith("<"):
        return s.strip("<>").split(":")[-1]
    return s.replace("\ufe0f", "")


def panel_embed(p: dict) -> discord.Embed:
    lines = []
    for r in p["roles"]:
        line = f"{r['emoji']}  <@&{r['role_id']}>"
        if r.get("detail"):
            line += f"  —  {r['detail']}"
        lines.append(line)
    emb = discord.Embed(
        title=p["title"],
        description="\n\n".join(lines) or "*ยังไม่มียศในหัวข้อนี้*",
        color=BLUE,
    )
    emb.set_footer(text="กดอิโมจิด้านล่างเพื่อรับยศ • กดซ้ำเพื่อเอาออก")
    return emb


async def panel_autocomplete(interaction: discord.Interaction, current: str):
    panels = gdata(interaction.guild_id)["panels"]
    out = []
    for mid, p in panels.items():
        ch = interaction.guild.get_channel(int(p["channel_id"]))
        ch_name = f"#{ch.name}" if ch else "ไม่พบห้อง"
        label = f"{p['title']} ({ch_name} | #{mid[-4:]})"
        if current.lower() in label.lower():
            out.append(app_commands.Choice(name=label[:100], value=mid))
    return out[:25]


async def panel_role_autocomplete(interaction: discord.Interaction, current: str):
    mid = interaction.namespace.panel
    p = gdata(interaction.guild_id)["panels"].get(str(mid))
    if not p:
        return []
    out = []
    for r in p["roles"]:
        role = interaction.guild.get_role(int(r["role_id"]))
        name = f"{r['emoji']} {role.name if role else r['role_id']}"
        if current.lower() in name.lower():
            out.append(app_commands.Choice(name=name[:100], value=str(r["role_id"])))
    return out[:25]


def role_problem(guild: discord.Guild, role: discord.Role) -> Optional[str]:
    if role.is_default() or role.managed:
        return "❌ ใช้ยศนี้ไม่ได้ (ยศ @everyone หรือยศของบอท/ระบบ)"
    if role >= guild.me.top_role:
        return "❌ ยศนี้สูงกว่าหรือเท่ากับยศบอท ย้ายยศบอทขึ้นไปให้สูงกว่าก่อน"
    return None


async def get_panel_message(guild: discord.Guild, p: dict) -> Optional[discord.Message]:
    ch = guild.get_channel(int(p["channel_id"]))
    if ch is None:
        return None
    try:
        return await ch.fetch_message(int(p["message_id"]))
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        return None


@tree.command(name="createpanel", description="สร้างกล่องกดอิโมจิรับยศ")
@admin_only
@app_commands.describe(
    title="ชื่อหัวข้อกล่องรับยศ",
    emoji="อิโมจิสำหรับกดรับยศ",
    role="ยศที่จะแจกเมื่อกด",
    detail="คำอธิบายสั้น ๆ ของยศ (ใส่หรือไม่ใส่ก็ได้)",
    channel="ห้องที่จะส่งกล่องรับยศ (ไม่ใส่ = ห้องปัจจุบัน)",
)
async def createpanel(
    interaction: discord.Interaction,
    title: app_commands.Range[str, 1, 200],
    emoji: str,
    role: discord.Role,
    detail: Optional[app_commands.Range[str, 1, 200]] = None,
    channel: Optional[discord.TextChannel] = None,
):
    prob = role_problem(interaction.guild, role)
    if prob:
        return await interaction.response.send_message(prob, ephemeral=True)
    channel = channel or interaction.channel
    await interaction.response.defer(ephemeral=True)
    p = {
        "title": title,
        "channel_id": channel.id,
        "message_id": 0,
        "roles": [{"emoji": emoji.strip(), "role_id": role.id, "detail": detail or ""}],
    }
    try:
        msg = await channel.send(embed=panel_embed(p))
    except discord.Forbidden:
        return await interaction.followup.send("❌ บอทส่งข้อความในห้องนั้นไม่ได้", ephemeral=True)
    try:
        await msg.add_reaction(emoji.strip())
    except discord.HTTPException:
        await msg.delete()
        return await interaction.followup.send(
            "❌ ใช้อิโมจินี้ไม่ได้ (ถ้าเป็นอิโมจิเซิร์ฟเวอร์ ต้องเป็นอิโมจิที่บอทเข้าถึงได้)", ephemeral=True
        )
    p["message_id"] = msg.id
    gdata(interaction.guild_id)["panels"][str(msg.id)] = p
    save_data()
    await interaction.followup.send(f"✅ สร้างกล่องรับยศ **{title}** แล้วที่ {channel.mention}", ephemeral=True)


@tree.command(name="addrole", description="เพิ่มยศใหม่เข้าไปในกล่องรับยศที่มีอยู่")
@admin_only
@app_commands.describe(panel="เลือกกล่องรับยศ", emoji="อิโมจิสำหรับกด", role="ยศที่จะเพิ่ม", detail="คำอธิบายยศ")
@app_commands.autocomplete(panel=panel_autocomplete)
async def addrole(
    interaction: discord.Interaction,
    panel: str,
    emoji: str,
    role: discord.Role,
    detail: Optional[app_commands.Range[str, 1, 200]] = None,
):
    g = gdata(interaction.guild_id)
    p = g["panels"].get(panel)
    if not p:
        return await interaction.response.send_message("⚠️ ไม่พบกล่องรับยศนี้", ephemeral=True)
    prob = role_problem(interaction.guild, role)
    if prob:
        return await interaction.response.send_message(prob, ephemeral=True)
    if len(p["roles"]) >= 20:
        return await interaction.response.send_message("❌ กล่องหนึ่งใส่ได้สูงสุด 20 ยศ", ephemeral=True)
    if any(ekey(r["emoji"]) == ekey(emoji) for r in p["roles"]):
        return await interaction.response.send_message("⚠️ อิโมจินี้ถูกใช้ในกล่องนี้แล้ว", ephemeral=True)
    if any(int(r["role_id"]) == role.id for r in p["roles"]):
        return await interaction.response.send_message("⚠️ ยศนี้อยู่ในกล่องนี้แล้ว", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    msg = await get_panel_message(interaction.guild, p)
    if msg is None:
        return await interaction.followup.send("❌ หาข้อความของกล่องรับยศไม่เจอ (อาจถูกลบไปแล้ว)", ephemeral=True)
    try:
        await msg.add_reaction(emoji.strip())
    except discord.HTTPException:
        return await interaction.followup.send("❌ ใช้อิโมจินี้ไม่ได้", ephemeral=True)
    p["roles"].append({"emoji": emoji.strip(), "role_id": role.id, "detail": detail or ""})
    save_data()
    await msg.edit(embed=panel_embed(p))
    await interaction.followup.send(f"✅ เพิ่ม {role.mention} ลงใน **{p['title']}** แล้ว", ephemeral=True)


@tree.command(name="removerole", description="ลบยศบางอันออกจากกล่องรับยศ")
@admin_only
@app_commands.describe(panel="เลือกกล่องรับยศ", role="เลือกยศที่จะลบออก")
@app_commands.autocomplete(panel=panel_autocomplete, role=panel_role_autocomplete)
async def removerole(interaction: discord.Interaction, panel: str, role: str):
    g = gdata(interaction.guild_id)
    p = g["panels"].get(panel)
    if not p:
        return await interaction.response.send_message("⚠️ ไม่พบกล่องรับยศนี้", ephemeral=True)
    entry = next((r for r in p["roles"] if str(r["role_id"]) == role), None)
    if not entry:
        return await interaction.response.send_message("⚠️ ไม่พบยศนี้ในกล่องรับยศ", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    p["roles"].remove(entry)
    save_data()
    msg = await get_panel_message(interaction.guild, p)
    if msg:
        try:
            await msg.edit(embed=panel_embed(p))
            await msg.clear_reaction(entry["emoji"])
        except discord.HTTPException:
            pass
    await interaction.followup.send(f"✅ ลบ <@&{entry['role_id']}> ออกจาก **{p['title']}** แล้ว", ephemeral=True)


@tree.command(name="deletepanel", description="ลบทิ้งทั้งข้อความกล่องรับยศให้หายไปเลย")
@admin_only
@app_commands.describe(panel="เลือกกล่องรับยศที่ต้องการลบทิ้งทั้งหมด")
@app_commands.autocomplete(panel=panel_autocomplete)
async def deletepanel(interaction: discord.Interaction, panel: str):
    g = gdata(interaction.guild_id)
    p = g["panels"].pop(panel, None)
    if not p:
        return await interaction.response.send_message("⚠️ ไม่พบกล่องรับยศนี้", ephemeral=True)
    save_data()
    await interaction.response.defer(ephemeral=True)
    msg = await get_panel_message(interaction.guild, p)
    if msg:
        await safe_delete(msg)
    await interaction.followup.send(f"🗑️ ลบข้อความกล่องรับยศ **{p['title']}** ทิ้งเรียบร้อยแล้ว", ephemeral=True)


@bot.event
async def on_raw_reaction_add(payload: discord.RawReactionActionEvent):
    if payload.guild_id is None or payload.user_id == bot.user.id:
        return
    p = gdata(payload.guild_id)["panels"].get(str(payload.message_id))
    if not p:
        return
    k = ekey(payload.emoji)
    entry = next((r for r in p["roles"] if ekey(r["emoji"]) == k), None)
    guild = bot.get_guild(payload.guild_id)
    if not entry or not guild:
        return
    member = payload.member or guild.get_member(payload.user_id)
    role = guild.get_role(int(entry["role_id"]))
    if member and role and not member.bot:
        try:
            await member.add_roles(role, reason="รับยศด้วยอิโมจิ")
        except discord.HTTPException:
            pass


@bot.event
async def on_raw_reaction_remove(payload: discord.RawReactionActionEvent):
    if payload.guild_id is None or payload.user_id == bot.user.id:
        return
    p = gdata(payload.guild_id)["panels"].get(str(payload.message_id))
    if not p:
        return
    k = ekey(payload.emoji)
    entry = next((r for r in p["roles"] if ekey(r["emoji"]) == k), None)
    guild = bot.get_guild(payload.guild_id)
    if not entry or not guild:
        return
    member = guild.get_member(payload.user_id)
    role = guild.get_role(int(entry["role_id"]))
    if member and role:
        try:
            await member.remove_roles(role, reason="เอายศออกด้วยอิโมจิ")
        except discord.HTTPException:
            pass


# ============================================================
#  9) ระบบส่งประกาศแบบหน้าเดียว (จำค่าเดิมไว้ถ้าเผลอกดออก)
# ============================================================
def get_announce_draft(guild_id: int, user_id: int, default_channel_id: int) -> dict:
    return ANNOUNCE_DRAFTS.setdefault(
        (guild_id, user_id),
        {
            "title": "",
            "body": "",
            "channel_id": default_channel_id,
            "role_id": None,  # None = ไม่แท็ก, "everyone" = @everyone, หรือ int role_id
        },
    )


def build_announce_embed(draft: dict, author: discord.abc.User) -> discord.Embed:
    raw_title = draft["title"].strip() or "ยังไม่ได้ใส่หัวข้อประกาศ"
    raw_body = draft["body"].strip() or "*ยังไม่ได้ใส่ข้อความประกาศ*"
    # ทำให้หัวข้อประกาศในเนื้อหาเป็นตัวใหญ่ (# ) และแสดงบนหัวกรอบด้วย
    big_heading = f"# {raw_title}\n\n" if draft["title"].strip() else ""
    emb = discord.Embed(
        title=f"📢 {raw_title}",
        description=(big_heading + raw_body)[:4096],
        color=BLUE,
        timestamp=datetime.now(timezone.utc),
    )
    emb.set_footer(text=f"ประกาศโดย {author.display_name}")
    return emb


def build_announce_status_text(guild: discord.Guild, draft: dict) -> str:
    ch = guild.get_channel(int(draft["channel_id"])) if draft.get("channel_id") else None
    ch_text = ch.mention if ch else "⚠️ ยังไม่ได้เลือกห้อง"
    rid = draft.get("role_id")
    if rid == "everyone":
        role_text = "@everyone"
    elif rid:
        r = guild.get_role(int(rid))
        role_text = r.mention if r else "ไม่พบยศ"
    else:
        role_text = "ไม่แท็กใคร"
    return (
        "📝 **แผงสร้างประกาศ (จำข้อความและตัวเลือกให้อัตโนมัติแม้เผลอกดปิด)**\n"
        f"• **ห้องที่จะส่ง:** {ch_text}\n"
        f"• **ยศที่แท็ก:** {role_text}\n"
        "เลือกห้อง เลือกยศ และกดปุ่ม **พิมพ์หัวข้อและข้อความ** ด้านล่างได้เลย"
    )


class AnnounceTextModal(discord.ui.Modal, title="📢 พิมพ์หัวข้อและข้อความประกาศ"):
    ann_title = discord.ui.TextInput(
        label="หัวข้อประกาศ (จะแสดงเป็นตัวใหญ่)",
        max_length=200,
        placeholder="เช่น ประกาศสำคัญจากเซิร์ฟเวอร์",
        required=True,
    )
    ann_body = discord.ui.TextInput(
        label="ข้อความประกาศ (ขึ้นบรรทัดใหม่ได้)",
        style=discord.TextStyle.paragraph,
        max_length=3500,
        placeholder="พิมพ์รายละเอียดประกาศที่นี่...",
        required=True,
    )

    def __init__(self, draft: dict, view: "AnnounceBuilderView"):
        super().__init__()
        self.draft = draft
        self.parent_view = view
        # ดึงข้อความเก่าที่เคยพิมพ์ค้างไว้กลับมาใส่ให้อัตโนมัติ
        self.ann_title.default = draft.get("title", "")
        self.ann_body.default = draft.get("body", "")

    async def on_submit(self, interaction: discord.Interaction):
        self.draft["title"] = str(self.ann_title).strip()
        self.draft["body"] = str(self.ann_body)
        emb = build_announce_embed(self.draft, interaction.user)
        status = build_announce_status_text(interaction.guild, self.draft)
        await interaction.response.edit_message(content=status, embed=emb, view=self.parent_view)


class AnnounceChannelSelect(discord.ui.ChannelSelect):
    def __init__(self, draft: dict):
        super().__init__(
            placeholder="1. เลือกห้องที่จะส่งประกาศ...",
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            min_values=1,
            max_values=1,
            row=0,
        )
        self.draft = draft

    async def callback(self, interaction: discord.Interaction):
        selected = self.values[0]
        self.draft["channel_id"] = selected.id
        emb = build_announce_embed(self.draft, interaction.user)
        status = build_announce_status_text(interaction.guild, self.draft)
        await interaction.response.edit_message(content=status, embed=emb, view=self.view)


class AnnounceRoleSelect(discord.ui.RoleSelect):
    def __init__(self, draft: dict):
        super().__init__(
            placeholder="2. เลือกยศที่ต้องการแท็ก (ข้ามได้ถ้าไม่แท็ก)...",
            min_values=0,
            max_values=1,
            row=1,
        )
        self.draft = draft

    async def callback(self, interaction: discord.Interaction):
        if self.values:
            role = self.values[0]
            self.draft["role_id"] = "everyone" if role.is_default() else role.id
        else:
            self.draft["role_id"] = None
        emb = build_announce_embed(self.draft, interaction.user)
        status = build_announce_status_text(interaction.guild, self.draft)
        await interaction.response.edit_message(content=status, embed=emb, view=self.view)


class AnnounceBuilderView(discord.ui.View):
    def __init__(self, author_id: int, draft: dict):
        super().__init__(timeout=900)
        self.author_id = author_id
        self.draft = draft
        self.add_item(AnnounceChannelSelect(draft))
        self.add_item(AnnounceRoleSelect(draft))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("❌ แผงนี้ไม่ใช่ของคุณ", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="พิมพ์หัวข้อและข้อความ", emoji="✏️", style=discord.ButtonStyle.primary, row=2)
    async def edit_text(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(AnnounceTextModal(self.draft, self))

    @discord.ui.button(label="ส่งประกาศ", emoji="📢", style=discord.ButtonStyle.success, row=2)
    async def send_announce(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.draft.get("title", "").strip() or not self.draft.get("body", "").strip():
            return await interaction.response.send_message(
                "⚠️ กรุณากดปุ่ม **พิมพ์หัวข้อและข้อความ** ให้ครบก่อนส่งประกาศ", ephemeral=True
            )
        ch = interaction.guild.get_channel(int(self.draft["channel_id"])) if self.draft.get("channel_id") else None
        if not isinstance(ch, (discord.TextChannel, discord.Thread)):
            return await interaction.response.send_message("⚠️ ไม่พบห้องที่เลือก กรุณาเลือกห้องใหม่", ephemeral=True)

        rid = self.draft.get("role_id")
        mention_text = None
        if rid == "everyone":
            mention_text = "@everyone"
        elif rid:
            r = interaction.guild.get_role(int(rid))
            if r:
                mention_text = r.mention

        emb = build_announce_embed(self.draft, interaction.user)
        try:
            await ch.send(
                content=mention_text,
                embed=emb,
                allowed_mentions=discord.AllowedMentions(roles=True, everyone=True),
            )
        except discord.Forbidden:
            return await interaction.response.send_message("❌ บอทไม่มีสิทธิ์ส่งข้อความในห้องนั้น", ephemeral=True)

        # ส่งสำเร็จแล้วจึงล้างร่างประกาศทิ้ง
        ANNOUNCE_DRAFTS.pop((interaction.guild_id, interaction.user.id), None)
        self.stop()
        await interaction.response.edit_message(
            content=f"✅ ส่งประกาศไปที่ {ch.mention} เรียบร้อยแล้ว!",
            embed=None,
            view=None,
        )

    @discord.ui.button(label="ล้างข้อความเริ่มใหม่", emoji="🗑️", style=discord.ButtonStyle.secondary, row=2)
    async def clear_draft(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.draft["title"] = ""
        self.draft["body"] = ""
        self.draft["role_id"] = None
        emb = build_announce_embed(self.draft, interaction.user)
        status = build_announce_status_text(interaction.guild, self.draft)
        await interaction.response.edit_message(content=status, embed=emb, view=self)


@tree.command(name="announce", description="สร้างประกาศในหน้าเดียว (เลือกห้อง เลือกยศ พิมพ์หัวข้อตัวใหญ่ และจำข้อความเดิม)")
@admin_only
async def announce(interaction: discord.Interaction):
    draft = get_announce_draft(interaction.guild_id, interaction.user.id, interaction.channel_id)
    emb = build_announce_embed(draft, interaction.user)
    status = build_announce_status_text(interaction.guild, draft)
    view = AnnounceBuilderView(interaction.user.id, draft)
    await interaction.response.send_message(content=status, embed=emb, view=view, ephemeral=True)


# ============================================================
#  10) ตัวตรวจข้อความอัตโนมัติ (คำต้องห้าม / ลิงก์ / สแปม)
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
    await bot.change_presence(activity=discord.Game(name="ดูแลเซิร์ฟเวอร์ 🛡️"))


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("❌ ไม่พบโทเคน: ตั้งค่า DISCORD_TOKEN ใน Environment Variable ของโฮสต์ (หรือไฟล์ .env) ก่อน")
    start_keep_alive()
    bot.run(TOKEN)