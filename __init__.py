from functools import cmp_to_key
from nonebot import CommandSession, on_command
from functools import cmp_to_key
from nonebot import CommandSession, on_command
from nonebot import permission as perm
from nonebot.argparse import ArgumentParser
import hoshino
from hoshino import Service, priv, util
from .config_image import get_image_services
from .utils import get_random_pic, get_path, get_json_data, write_json_data
from nonebot import MessageSegment
from PIL import Image, UnidentifiedImageError
import base64
from io import BytesIO
import os
import tempfile
from typing import Optional
from .config import *


images_path = get_path("data", "imgs")
data_path = get_path("data")

PRIV_TIP = f"群主={priv.OWNER} 群管={priv.ADMIN} 群员={priv.NORMAL} bot维护组={priv.SUPERUSER}"


def bytes_to_base64_uri(data: bytes) -> str:
    """将图片二进制内容编码为 OneBot v11 的 base64:// URI。"""
    if not data:
        raise ValueError("图片数据不能为空")
    return f"base64://{base64.b64encode(data).decode('ascii')}"


def image_to_jpeg_bytes(image: Image.Image, quality: int = QUALITY) -> bytes:
    """将 Pillow 图片转换为 RGB JPEG 二进制内容。"""
    buffer = BytesIO()
    if image.mode == "RGB":
        image.save(buffer, format="JPEG", quality=quality)
        return buffer.getvalue()

    rgb_image = image.convert("RGB")
    try:
        rgb_image.save(buffer, format="JPEG", quality=quality)
    finally:
        if rgb_image is not image:
            rgb_image.close()
    return buffer.getvalue()


def _read_cached_image_bytes(file_path: str) -> Optional[bytes]:
    """读取并校验缓存图片字节；缺失、不可读、为空、非 JPEG 或损坏时返回 None。"""
    try:
        with open(file_path, "rb") as f:
            data = f.read()
    except FileNotFoundError:
        return None
    except OSError:
        hoshino.logger.warning(f"[WARNING] 读取缓存图片失败，将重新生成：{file_path}")
        return None

    if not data:
        hoshino.logger.warning(f"[WARNING] 缓存图片为空，将重新生成：{file_path}")
        return None

    try:
        with Image.open(BytesIO(data)) as img:
            if img.format != "JPEG":
                hoshino.logger.warning(
                    f"[WARNING] 缓存图片格式异常（{img.format}），将重新生成：{file_path}"
                )
                return None
            img.load()
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError):
        hoshino.logger.warning(f"[WARNING] 缓存图片已损坏，将重新生成：{file_path}")
        return None

    return data


def _write_file_atomic(file_path: str, data: bytes) -> None:
    """确保目录存在并通过同目录临时文件原子替换写入缓存文件。"""
    target_dir = os.path.dirname(os.path.abspath(file_path))
    os.makedirs(target_dir, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target_dir,
            prefix=".tmp_",
            suffix=".jpg",
            delete=False,
        ) as tmp_file:
            tmp_path = tmp_file.name
            tmp_file.write(data)
            tmp_file.flush()
        os.replace(tmp_path, file_path)
    except Exception:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


@on_command(
    "lssv",
    aliases=("服务列表", "功能列表"),
    permission=perm.GROUP_ADMIN | perm.GROUP_OWNER,
    only_to_me=False,
    shell_like=True,
)
async def send_image_lssv(session: CommandSession):
    parser = ArgumentParser(session=session)
    parser.add_argument("-a", "--all", action="store_true")
    parser.add_argument("-H", "--hidden", action="store_true")
    parser.add_argument("-g", "--group", type=int, default=0)
    args = parser.parse_args(session.argv)
    group_id = str(session.ctx.group_id)

    verbose_all = args.all
    only_hidden = args.hidden
    if session.ctx["user_id"] in session.bot.config.SUPERUSERS:
        gid = args.group or session.ctx.get("group_id")
        if not gid:
            session.finish("Usage: -g|--group <group_id> [-a|--all]")
    else:
        gid = session.ctx["group_id"]

    svs = Service.get_loaded_services().values()
    svs = map(lambda sv: (sv, sv.check_enabled(gid)), svs)
    key = cmp_to_key(
        lambda x, y: (y[1] - x[1])
        or (-1 if x[0].name < y[0].name else 1 if x[0].name > y[0].name else 0)
    )
    svs = sorted(svs, key=key)

    svs_list = {}

    for sv, on in svs:
        if verbose_all or (sv.visible ^ only_hidden):
            status = True if on else False
            svs_list[str(sv.name)] = status

    base_w = 850
    based_h = 850 + 155 * len(svs_list)

    previous_services_path = os.path.join(data_path, "previous_services_data.json")
    cache_image_path = os.path.join(images_path, f"config{group_id}.jpg")
    bg_image_path = os.path.join(images_path, "bg.png")

    previous_services_data = get_json_data(file_path=previous_services_path)
    previous_services_data = (
        previous_services_data[group_id]
        if (
            previous_services_data is not None
            and group_id in previous_services_data.keys()
        )
        else {}
    )

    # 缓存命中时无需下载背景图，先查缓存再下载
    if previous_services_data == svs_list:
        cached_bytes = _read_cached_image_bytes(cache_image_path)
        if cached_bytes is not None:
            await session.finish(
                MessageSegment.image(bytes_to_base64_uri(cached_bytes))
            )
            return

    bg_image = None
    sv_image = None
    try:
        if RANDOM_BG or not os.path.exists(bg_image_path):
            bg_image = await get_random_pic("bg.png")
        else:
            try:
                bg_image = Image.open(bg_image_path)
                bg_image.load()
            except (UnidentifiedImageError, OSError):
                if bg_image is not None:
                    bg_image.close()
                    bg_image = None
                hoshino.logger.error("[WARNING] `bg.png`图片丢失或损坏，正在获取随机背景图片。")
                bg_image = await get_random_pic(file_name="bg.png")

        sv_image = await get_image_services(
            image=bg_image,
            group_id=group_id,
            sv_list=svs_list,
            width=base_w,
            height=based_h,
        )
        image_bytes = image_to_jpeg_bytes(sv_image, quality=QUALITY)
    finally:
        if sv_image is not None:
            sv_image.close()
        if bg_image is not None and bg_image is not sv_image:
            bg_image.close()

    _write_file_atomic(cache_image_path, image_bytes)
    try:
        write_json_data(
            file_path=previous_services_path,
            content={group_id: svs_list},
        )
    except (OSError, ValueError):
        try:
            os.unlink(cache_image_path)
        except OSError:
            pass
        hoshino.logger.warning(
            f"[WARNING] 写入服务状态缓存失败，已清理图片缓存：{previous_services_path}"
        )
    except Exception:
        try:
            os.unlink(cache_image_path)
        except OSError:
            pass
        raise

    await session.send(MessageSegment.image(bytes_to_base64_uri(image_bytes)))


@on_command(
    "enable", aliases=("启用", "打开"), permission=perm.GROUP, only_to_me=False
)
async def enable_service(session: CommandSession):
    await switch_service(session, turn_on=True)


@on_command("disable", aliases=("禁用"), permission=perm.GROUP, only_to_me=False)
async def disable_service(session: CommandSession):
    await switch_service(session, turn_on=False)


async def switch_service(session: CommandSession, turn_on: bool):
    action_tip = "启用" if turn_on else "禁用"
    if session.ctx["message_type"] == "group":
        names = session.current_arg_text.split()
        if not names:
            session.finish(f"空格后接要{action_tip}的服务名", at_sender=True)
        group_id = session.ctx["group_id"]
        svs = Service.get_loaded_services()
        succ, notfound = [], []
        for name in names:
            if name in svs:
                sv = svs[name]
                u_priv = priv.get_user_priv(session.ctx)
                if u_priv >= sv.manage_priv:
                    sv.set_enable(group_id) if turn_on else sv.set_disable(group_id)
                    succ.append(name)
                else:
                    try:
                        await session.send(
                            f"权限不足！{action_tip}{name}需要：{sv.manage_priv}，您的：{u_priv}\n{PRIV_TIP}",
                            at_sender=True,
                        )
                    except:
                        pass
            else:
                notfound.append(util.filt_message(name))
        msg = []
        if succ:
            msg.append(f"已{action_tip}服务：" + ", ".join(succ))
        if notfound:
            msg.append("未找到服务：" + ", ".join(notfound))
        if msg:
            session.finish("\n".join(msg), at_sender=True)

    else:
        if session.ctx["user_id"] not in session.bot.config.SUPERUSERS:
            return
        args = session.current_arg_text.split()
        if len(args) < 2:
            session.finish("Usage: <service_name> <group_id1> [<group_id2>, ...]")
        name, *group_ids = args
        svs = Service.get_loaded_services()
        if name not in svs:
            session.finish(f"未找到服务：{name}")
        sv = svs[name]
        succ = []
        for gid in group_ids:
            try:
                gid = int(gid)
                sv.set_enable(gid) if turn_on else sv.set_disable(gid)
                succ.append(gid)
            except:
                try:
                    await session.send(f"非法群号：{gid}")
                except:
                    pass
        session.finish(f"服务{name}已于{len(succ)}个群内{action_tip}：{succ}")
