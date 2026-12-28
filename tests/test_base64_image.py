import argparse
import asyncio
import base64
import builtins
import contextlib
import importlib.util
from io import BytesIO
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest import mock

from PIL import Image


REPO_ROOT = Path(__file__).resolve().parents[1]


class _FinishedException(Exception):
    """模拟 NoneBot1 session.finish 抛出的中断异常。"""


class _FakeCtx(dict):
    """同时支持字典与属性访问的上下文对象，贴合 aiocqhttp Event。"""

    def __getattr__(self, item):
        try:
            return self[item]
        except KeyError as exc:
            raise AttributeError(item) from exc


class _FakeService:
    def __init__(self, name: str, enabled: bool = True, visible: bool = True):
        self.name = name
        self._enabled = enabled
        self.visible = visible

    def check_enabled(self, _gid) -> bool:
        return self._enabled


class _FakeSession:
    def __init__(self, group_id: int, argv=None, user_id: int = 10001, finish_raises: bool = True):
        self.ctx = _FakeCtx(group_id=group_id, user_id=user_id, message_type="group")
        self.argv = list(argv or [])
        self.bot = types.SimpleNamespace(config=types.SimpleNamespace(SUPERUSERS={}))
        self.sent = []
        self.finished = []
        self._finish_raises = finish_raises

    async def send(self, message):
        self.sent.append(message)

    async def finish(self, message):
        self.finished.append(message)
        if self._finish_raises:
            raise _FinishedException()


def _make_stub_modules(services):
    """构造隔离内存中的 nonebot/hoshino 及可选网络库桩模块。"""
    nonebot_mod = types.ModuleType("nonebot")

    def on_command(*_args, **_kwargs):
        def decorator(func):
            return func

        return decorator

    class MessageSegment:
        @staticmethod
        def image(file: str):
            return {"type": "image", "data": {"file": file}}

    nonebot_mod.CommandSession = object
    nonebot_mod.on_command = on_command
    nonebot_mod.MessageSegment = MessageSegment

    perm_mod = types.ModuleType("nonebot.permission")
    perm_mod.GROUP_ADMIN = 1
    perm_mod.GROUP_OWNER = 2
    perm_mod.GROUP = 4
    nonebot_mod.permission = perm_mod

    argparse_mod = types.ModuleType("nonebot.argparse")

    class _SessionArgumentParser(argparse.ArgumentParser):
        def __init__(self, session=None, *args, **kwargs):
            self.session = session
            super().__init__(*args, **kwargs)

    argparse_mod.ArgumentParser = _SessionArgumentParser

    hoshino_mod = types.ModuleType("hoshino")
    hoshino_mod.logger = mock.MagicMock()

    class _ServiceRegistry:
        @staticmethod
        def get_loaded_services():
            return services

    hoshino_mod.Service = _ServiceRegistry
    hoshino_mod.priv = types.SimpleNamespace(OWNER=30, ADMIN=20, NORMAL=10, SUPERUSER=999)
    hoshino_mod.util = types.SimpleNamespace(filt_message=lambda s: s)

    requests_mod = types.ModuleType("requests")
    httpx_mod = types.ModuleType("httpx")
    aiohttp_mod = types.ModuleType("aiohttp")
    aiohttp_client_mod = types.ModuleType("aiohttp.client")
    aiohttp_client_mod.ClientSession = object
    aiohttp_mod.client = aiohttp_client_mod

    return {
        "nonebot": nonebot_mod,
        "nonebot.permission": perm_mod,
        "nonebot.argparse": argparse_mod,
        "hoshino": hoshino_mod,
        "requests": requests_mod,
        "httpx": httpx_mod,
        "aiohttp": aiohttp_mod,
        "aiohttp.client": aiohttp_client_mod,
    }


def _load_plugin_module(services):
    """在不污染全局 sys.modules 的前提下加载真实 __init__.py 包。"""
    pkg_name = "_image_lssv_test_pkg"
    stubs = _make_stub_modules(services)
    for name in list(sys.modules):
        if name == pkg_name or name.startswith(f"{pkg_name}."):
            sys.modules.pop(name, None)

    with mock.patch.dict(sys.modules, stubs, clear=False):
        spec = importlib.util.spec_from_file_location(
            pkg_name,
            str(REPO_ROOT / "__init__.py"),
            submodule_search_locations=[str(REPO_ROOT)],
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[pkg_name] = module
        try:
            spec.loader.exec_module(module)
            config_image_mod = sys.modules.get(f"{pkg_name}.config_image")
        finally:
            for name in list(sys.modules):
                if name == pkg_name or name.startswith(f"{pkg_name}."):
                    sys.modules.pop(name, None)
    return module, config_image_mod


def _make_jpeg_bytes(color=(64, 128, 192), size=(32, 24), quality=60) -> bytes:
    buf = BytesIO()
    with Image.new("RGB", size, color) as img:
        img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def _make_patterned_image(mode="RGB", size=(128, 128)) -> Image.Image:
    img = Image.new(mode, size)
    pixels = img.load()
    width, height = size
    for y in range(height):
        for x in range(width):
            r = (x * 37) % 256
            g = (y * 53) % 256
            b = ((x ^ y) * 19) % 256
            if mode == "RGBA":
                pixels[x, y] = (r, g, b, 200)
            else:
                pixels[x, y] = (r, g, b)
    return img


def _make_patterned_jpeg_bytes(size=(128, 128), quality=80) -> bytes:
    buf = BytesIO()
    with _make_patterned_image("RGB", size=size) as img:
        img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def _make_patterned_png_bytes(size=(128, 128)) -> bytes:
    buf = BytesIO()
    with _make_patterned_image("RGB", size=size) as img:
        img.save(buf, format="PNG")
    return buf.getvalue()


def _decode_base64_image_segment(segment) -> bytes:
    assert segment["type"] == "image"
    file_uri = segment["data"]["file"]
    assert file_uri.startswith("base64://"), f"期望 base64:// 前缀，实际为: {file_uri!r}"
    assert "file://" not in file_uri
    assert "data:image" not in file_uri
    encoded = file_uri[len("base64://") :]
    assert "\n" not in encoded and "\r" not in encoded
    return base64.b64decode(encoded, validate=True)


class TestBase64ImageSending(unittest.TestCase):
    def setUp(self):
        self.services = {
            "svc_alpha": _FakeService("svc_alpha", enabled=True, visible=True),
            "svc_beta": _FakeService("svc_beta", enabled=False, visible=True),
        }
        self.plugin, self._config_image_mod = _load_plugin_module(self.services)
        self.expected_sv_list = {"svc_alpha": True, "svc_beta": False}
        self.group_id = 123456789

    def tearDown(self):
        if self._config_image_mod is not None:
            for attr in ("config_on", "config_off", "mask_pic", "ring_pic", "line_pic"):
                img = getattr(self._config_image_mod, attr, None)
                if img is not None and hasattr(img, "close"):
                    img.close()

    def _prepare_temp_env(self, tmp_root: str, previous_data: dict):
        """在临时目录（含空格与中文）中初始化运行时路径。"""
        data_dir = os.path.join(tmp_root, "测试 数据 目录")
        images_dir = os.path.join(data_dir, "图片 缓存 imgs")
        os.makedirs(images_dir, exist_ok=True)
        bg_path = os.path.join(images_dir, "bg.png")
        with Image.new("RGB", (64, 64), (20, 40, 60)) as bg:
            bg.save(bg_path, format="PNG")
        prev_path = os.path.join(data_dir, "previous_services_data.json")
        with open(prev_path, "w", encoding="utf-8") as f:
            json.dump(previous_data, f)
        return data_dir, images_dir, prev_path

    def _run_lssv(self, session):
        try:
            asyncio.run(self.plugin.send_image_lssv(session))
        except _FinishedException:
            pass

    def test_bytes_to_base64_uri_valid_and_empty(self):
        raw = _make_jpeg_bytes()
        uri = self.plugin.bytes_to_base64_uri(raw)
        self.assertTrue(uri.startswith("base64://"))
        self.assertNotIn("file://", uri)
        self.assertNotIn("\n", uri)
        self.assertEqual(base64.b64decode(uri[len("base64://") :], validate=True), raw)

        with self.assertRaises(ValueError):
            self.plugin.bytes_to_base64_uri(b"")

    def test_image_to_jpeg_bytes_converts_rgba_and_respects_quality(self):
        with _make_patterned_image("RGBA", size=(64, 64)) as rgba:
            converted_copies = []
            real_convert = rgba.convert

            def tracked_convert(mode=None, *args, **kwargs):
                converted = real_convert(mode, *args, **kwargs)
                orig_close = converted.close
                close_spy = mock.MagicMock(side_effect=orig_close)
                converted.close = close_spy
                converted_copies.append(close_spy)
                return converted

            rgba_close_spy = mock.MagicMock(side_effect=rgba.close)
            rgba.close = rgba_close_spy
            rgba.convert = tracked_convert

            low_bytes = self.plugin.image_to_jpeg_bytes(rgba, quality=20)
            high_bytes = self.plugin.image_to_jpeg_bytes(rgba, quality=95)

            self.assertEqual(rgba_close_spy.call_count, 0)
            self.assertEqual(len(converted_copies), 2)
            for spy in converted_copies:
                spy.assert_called_once()

        self.assertGreater(len(low_bytes), 0)
        self.assertGreater(len(high_bytes), len(low_bytes))
        with Image.open(BytesIO(low_bytes)) as img:
            self.assertEqual(img.format, "JPEG")
            self.assertEqual(img.mode, "RGB")
            self.assertEqual(img.size, (64, 64))

    def test_image_to_jpeg_bytes_rgb_avoids_copy_and_preserves_caller_image(self):
        with Image.new("RGB", (48, 32), (100, 150, 200)) as rgb:
            orig_close = rgb.close
            close_spy = mock.MagicMock(side_effect=orig_close)
            rgb.close = close_spy
            rgb.convert = mock.MagicMock(side_effect=AssertionError("RGB 图不应调用 convert 复制"))

            data = self.plugin.image_to_jpeg_bytes(rgb, quality=80)

            rgb.convert.assert_not_called()
            close_spy.assert_not_called()
            self.assertEqual(rgb.getpixel((0, 0)), (100, 150, 200))

        with Image.open(BytesIO(data)) as img:
            self.assertEqual(img.format, "JPEG")
            self.assertEqual(img.mode, "RGB")
            self.assertEqual(img.size, (48, 32))

    def test_cache_miss_writes_atomic_cache_and_sends_matching_base64(self):
        with tempfile.TemporaryDirectory() as tmp_root:
            data_dir, images_dir, prev_path = self._prepare_temp_env(tmp_root, previous_data={})
            expected_cache_path = os.path.join(images_dir, f"config{self.group_id}.jpg")
            rendered_size = (850, 850 + 155 * len(self.expected_sv_list))

            async def fake_render(image, group_id, sv_list, width, height):
                self.assertEqual(group_id, str(self.group_id))
                self.assertEqual(sv_list, self.expected_sv_list)
                self.assertEqual((width, height), rendered_size)
                return Image.new("RGBA", rendered_size, (30, 60, 90, 255))

            session = _FakeSession(self.group_id)
            with contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.object(self.plugin, "data_path", data_dir))
                stack.enter_context(mock.patch.object(self.plugin, "images_path", images_dir))
                stack.enter_context(mock.patch.object(self.plugin, "RANDOM_BG", False))
                stack.enter_context(
                    mock.patch.object(self.plugin, "get_image_services", side_effect=fake_render)
                )
                self._run_lssv(session)

            self.assertEqual(len(session.finished), 0)
            self.assertEqual(len(session.sent), 1)
            sent_bytes = _decode_base64_image_segment(session.sent[0])

            self.assertTrue(os.path.exists(expected_cache_path))
            with open(expected_cache_path, "rb") as f:
                disk_bytes = f.read()
            self.assertEqual(sent_bytes, disk_bytes)

            with Image.open(BytesIO(sent_bytes)) as img:
                self.assertEqual(img.format, "JPEG")
                self.assertEqual(img.size, rendered_size)

            leftover_tmps = [
                name for name in os.listdir(images_dir) if name.startswith(".tmp_")
            ]
            self.assertEqual(leftover_tmps, [])

            with open(prev_path, "r", encoding="utf-8") as f:
                self.assertEqual(json.load(f), {str(self.group_id): self.expected_sv_list})

    def test_cache_hit_finishes_base64_without_rerender_or_download(self):
        with tempfile.TemporaryDirectory() as tmp_root:
            data_dir, images_dir, _ = self._prepare_temp_env(
                tmp_root,
                previous_data={str(self.group_id): self.expected_sv_list},
            )
            cache_path = os.path.join(images_dir, f"config{self.group_id}.jpg")
            cached_jpeg = _make_jpeg_bytes(color=(200, 100, 50), size=(40, 30), quality=75)
            with open(cache_path, "wb") as f:
                f.write(cached_jpeg)

            session = _FakeSession(self.group_id, finish_raises=False)
            with contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.object(self.plugin, "data_path", data_dir))
                stack.enter_context(mock.patch.object(self.plugin, "images_path", images_dir))
                stack.enter_context(mock.patch.object(self.plugin, "RANDOM_BG", True))
                stack.enter_context(
                    mock.patch.object(
                        self.plugin,
                        "get_random_pic",
                        side_effect=AssertionError("缓存命中不应下载背景图"),
                    )
                )
                stack.enter_context(
                    mock.patch.object(
                        self.plugin,
                        "get_image_services",
                        side_effect=AssertionError("缓存命中不应重新渲染"),
                    )
                )
                stack.enter_context(
                    mock.patch.object(
                        self.plugin,
                        "write_json_data",
                        side_effect=AssertionError("缓存命中不应重写状态缓存"),
                    )
                )
                self._run_lssv(session)

            self.assertEqual(len(session.sent), 0)
            self.assertEqual(len(session.finished), 1)
            sent_bytes = _decode_base64_image_segment(session.finished[0])
            self.assertEqual(sent_bytes, cached_jpeg)

    def test_cache_fallback_on_empty_corrupted_truncated_png_and_oserror(self):
        valid_jpeg = _make_patterned_jpeg_bytes(size=(128, 128), quality=80)
        self.assertGreater(len(valid_jpeg), 700)
        valid_png = _make_patterned_png_bytes(size=(64, 64))
        cases = [
            ("empty", b"", False),
            ("corrupted", b"not-a-valid-jpeg", False),
            ("truncated_header", valid_jpeg[:16], False),
            ("truncated_tail_2_bytes", valid_jpeg[:-2], False),
            ("truncated_scan_700_bytes", valid_jpeg[:700], False),
            ("valid_png_in_jpg_path", valid_png, False),
            ("oserror", valid_jpeg, True),
        ]
        for label, seed_bytes, raise_oserror in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp_root:
                    data_dir, images_dir, _ = self._prepare_temp_env(
                        tmp_root,
                        previous_data={str(self.group_id): self.expected_sv_list},
                    )
                    cache_path = os.path.join(images_dir, f"config{self.group_id}.jpg")
                    with open(cache_path, "wb") as f:
                        f.write(seed_bytes)

                    async def fake_render(image, group_id, sv_list, width, height):
                        return Image.new("RGBA", (64, 64), (220, 80, 40, 255))

                    real_open = builtins.open

                    def flaky_open(file, mode="r", *args, **kwargs):
                        if (
                            raise_oserror
                            and os.path.abspath(str(file)) == os.path.abspath(cache_path)
                            and "rb" in mode
                        ):
                            raise OSError("模拟读取权限异常")
                        return real_open(file, mode, *args, **kwargs)

                    session = _FakeSession(self.group_id)
                    self.plugin.hoshino.logger.warning.reset_mock()
                    with contextlib.ExitStack() as stack:
                        stack.enter_context(mock.patch.object(self.plugin, "data_path", data_dir))
                        stack.enter_context(mock.patch.object(self.plugin, "images_path", images_dir))
                        stack.enter_context(mock.patch.object(self.plugin, "RANDOM_BG", False))
                        stack.enter_context(
                            mock.patch.object(
                                self.plugin, "get_image_services", side_effect=fake_render
                            )
                        )
                        stack.enter_context(mock.patch("builtins.open", side_effect=flaky_open))
                        self._run_lssv(session)

                    self.assertEqual(len(session.finished), 0)
                    self.assertEqual(len(session.sent), 1)
                    self.plugin.hoshino.logger.warning.assert_called_once()

                    sent_bytes = _decode_base64_image_segment(session.sent[0])
                    self.assertNotEqual(sent_bytes, seed_bytes)
                    with open(cache_path, "rb") as f:
                        disk_bytes = f.read()
                    self.assertEqual(sent_bytes, disk_bytes)
                    with Image.open(BytesIO(sent_bytes)) as img:
                        self.assertEqual(img.format, "JPEG")
                        self.assertEqual(img.size, (64, 64))
                        img.load()

    def test_render_and_replace_failure_keep_old_state_and_retry_renders_new_image(self):
        old_state = {"svc_alpha": True, "svc_beta": True}
        old_jpeg = _make_jpeg_bytes(color=(15, 25, 35), size=(48, 32), quality=70)
        failure_cases = [
            ("render_runtime_error", RuntimeError("模拟渲染异常")),
            ("replace_permission_error", PermissionError("模拟替换权限异常")),
        ]
        for label, exc in failure_cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp_root:
                    data_dir, images_dir, prev_path = self._prepare_temp_env(
                        tmp_root,
                        previous_data={str(self.group_id): old_state},
                    )
                    cache_path = os.path.join(images_dir, f"config{self.group_id}.jpg")
                    with open(cache_path, "wb") as f:
                        f.write(old_jpeg)

                    async def failing_render(image, group_id, sv_list, width, height):
                        raise exc

                    async def ok_render(image, group_id, sv_list, width, height):
                        return Image.new("RGB", (64, 48), (230, 40, 40))

                    first_session = _FakeSession(self.group_id)
                    with contextlib.ExitStack() as stack:
                        stack.enter_context(mock.patch.object(self.plugin, "data_path", data_dir))
                        stack.enter_context(mock.patch.object(self.plugin, "images_path", images_dir))
                        stack.enter_context(mock.patch.object(self.plugin, "RANDOM_BG", False))
                        if label == "render_runtime_error":
                            stack.enter_context(
                                mock.patch.object(
                                    self.plugin, "get_image_services", side_effect=failing_render
                                )
                            )
                        else:
                            stack.enter_context(
                                mock.patch.object(
                                    self.plugin, "get_image_services", side_effect=ok_render
                                )
                            )
                            stack.enter_context(
                                mock.patch.object(self.plugin.os, "replace", side_effect=exc)
                            )
                        with self.assertRaises(type(exc)):
                            self._run_lssv(first_session)

                    self.assertEqual(first_session.sent, [])
                    self.assertEqual(first_session.finished, [])
                    with open(prev_path, "r", encoding="utf-8") as f:
                        self.assertEqual(json.load(f), {str(self.group_id): old_state})
                    with open(cache_path, "rb") as f:
                        self.assertEqual(f.read(), old_jpeg)
                    self.assertEqual(
                        [n for n in os.listdir(images_dir) if n.startswith(".tmp_")],
                        [],
                    )

                    # 下一次重试不应误命中旧图，而应重新渲染并发送新图
                    retry_session = _FakeSession(self.group_id)
                    with contextlib.ExitStack() as stack:
                        stack.enter_context(mock.patch.object(self.plugin, "data_path", data_dir))
                        stack.enter_context(mock.patch.object(self.plugin, "images_path", images_dir))
                        stack.enter_context(mock.patch.object(self.plugin, "RANDOM_BG", False))
                        stack.enter_context(
                            mock.patch.object(
                                self.plugin, "get_image_services", side_effect=ok_render
                            )
                        )
                        self._run_lssv(retry_session)

                    self.assertEqual(retry_session.finished, [])
                    self.assertEqual(len(retry_session.sent), 1)
                    sent_bytes = _decode_base64_image_segment(retry_session.sent[0])
                    self.assertNotEqual(sent_bytes, old_jpeg)
                    with open(cache_path, "rb") as f:
                        self.assertEqual(f.read(), sent_bytes)
                    with Image.open(BytesIO(sent_bytes)) as img:
                        self.assertEqual(img.format, "JPEG")
                        self.assertEqual(img.size, (64, 48))
                        img.load()
                    with open(prev_path, "r", encoding="utf-8") as f:
                        self.assertEqual(
                            json.load(f), {str(self.group_id): self.expected_sv_list}
                        )

    def test_write_json_failure_cleans_mismatched_cache_and_still_sends_image(self):
        old_state = {"svc_alpha": True, "svc_beta": True}
        with tempfile.TemporaryDirectory() as tmp_root:
            data_dir, images_dir, prev_path = self._prepare_temp_env(
                tmp_root,
                previous_data={str(self.group_id): old_state},
            )
            cache_path = os.path.join(images_dir, f"config{self.group_id}.jpg")
            with open(cache_path, "wb") as f:
                f.write(_make_jpeg_bytes(color=(10, 10, 10), size=(32, 32)))

            async def ok_render(image, group_id, sv_list, width, height):
                return Image.new("RGB", (64, 48), (40, 180, 90))

            session = _FakeSession(self.group_id)
            self.plugin.hoshino.logger.warning.reset_mock()
            with contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.object(self.plugin, "data_path", data_dir))
                stack.enter_context(mock.patch.object(self.plugin, "images_path", images_dir))
                stack.enter_context(mock.patch.object(self.plugin, "RANDOM_BG", False))
                stack.enter_context(
                    mock.patch.object(self.plugin, "get_image_services", side_effect=ok_render)
                )
                stack.enter_context(
                    mock.patch.object(
                        self.plugin,
                        "write_json_data",
                        side_effect=OSError("模拟状态文件写入失败"),
                    )
                )
                self._run_lssv(session)

            self.assertEqual(len(session.sent), 1)
            self.assertEqual(session.finished, [])
            self.plugin.hoshino.logger.warning.assert_called_once()
            self.assertFalse(os.path.exists(cache_path))
            with open(prev_path, "r", encoding="utf-8") as f:
                self.assertEqual(json.load(f), {str(self.group_id): old_state})

    def test_random_bg_or_missing_bg_reuses_and_closes_downloaded_image(self):
        for label, random_bg, remove_bg in (
            ("random_bg_true", True, False),
            ("bg_missing", False, True),
        ):
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp_root:
                    data_dir, images_dir, _ = self._prepare_temp_env(tmp_root, previous_data={})
                    bg_path = os.path.join(images_dir, "bg.png")
                    if remove_bg:
                        os.unlink(bg_path)

                    downloaded_img = Image.new("RGB", (64, 64), (11, 22, 33))
                    close_spy = mock.MagicMock(side_effect=downloaded_img.close)
                    downloaded_img.close = close_spy
                    seen_bg_images = []

                    async def fake_random_pic(file_name):
                        self.assertEqual(file_name, "bg.png")
                        return downloaded_img

                    async def fake_render(image, group_id, sv_list, width, height):
                        seen_bg_images.append(image)
                        return Image.new("RGB", (64, 64), (44, 55, 66))

                    real_image_open = self.plugin.Image.open

                    def guard_image_open(fp, *args, **kwargs):
                        if isinstance(fp, (str, os.PathLike)) and os.path.abspath(
                            str(fp)
                        ) == os.path.abspath(bg_path):
                            raise AssertionError("下载背景图后不应重复 Image.open(bg.png)")
                        return real_image_open(fp, *args, **kwargs)

                    session = _FakeSession(self.group_id)
                    with contextlib.ExitStack() as stack:
                        stack.enter_context(mock.patch.object(self.plugin, "data_path", data_dir))
                        stack.enter_context(
                            mock.patch.object(self.plugin, "images_path", images_dir)
                        )
                        stack.enter_context(mock.patch.object(self.plugin, "RANDOM_BG", random_bg))
                        stack.enter_context(
                            mock.patch.object(
                                self.plugin, "get_random_pic", side_effect=fake_random_pic
                            )
                        )
                        stack.enter_context(
                            mock.patch.object(
                                self.plugin, "get_image_services", side_effect=fake_render
                            )
                        )
                        stack.enter_context(
                            mock.patch.object(
                                self.plugin.Image, "open", side_effect=guard_image_open
                            )
                        )
                        self._run_lssv(session)

                    self.assertEqual(seen_bg_images, [downloaded_img])
                    close_spy.assert_called_once()
                    self.assertEqual(len(session.sent), 1)

    def test_corrupted_bg_png_triggers_fallback_and_closes_handles(self):
        valid_png = _make_patterned_png_bytes(size=(128, 128))
        bg_cases = [
            ("unidentified_garbage", b"not-a-png-at-all", False),
            ("truncated_png_oserror", valid_png[: len(valid_png) // 2], True),
        ]
        for label, bad_bg_bytes, expect_opened_before_load in bg_cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp_root:
                    data_dir, images_dir, _ = self._prepare_temp_env(tmp_root, previous_data={})
                    bg_path = os.path.join(images_dir, "bg.png")
                    with open(bg_path, "wb") as f:
                        f.write(bad_bg_bytes)

                    opened_broken_close_spies = []
                    fallback_bg = Image.new("RGB", (64, 64), (70, 80, 90))
                    fallback_close_spy = mock.MagicMock(side_effect=fallback_bg.close)
                    fallback_bg.close = fallback_close_spy

                    real_image_open = self.plugin.Image.open

                    def tracked_open(fp, *args, **kwargs):
                        img = real_image_open(fp, *args, **kwargs)
                        if isinstance(fp, (str, os.PathLike)) and os.path.abspath(
                            str(fp)
                        ) == os.path.abspath(bg_path):
                            spy = mock.MagicMock(side_effect=img.close)
                            img.close = spy
                            opened_broken_close_spies.append(spy)
                        return img

                    async def fake_random_pic(file_name="bg.png"):
                        self.assertEqual(file_name, "bg.png")
                        if expect_opened_before_load:
                            self.assertEqual(len(opened_broken_close_spies), 1)
                            opened_broken_close_spies[0].assert_called_once()
                        return fallback_bg

                    async def fake_render(image, group_id, sv_list, width, height):
                        self.assertIs(image, fallback_bg)
                        return Image.new("RGB", (64, 64), (100, 110, 120))

                    session = _FakeSession(self.group_id)
                    self.plugin.hoshino.logger.error.reset_mock()
                    with contextlib.ExitStack() as stack:
                        stack.enter_context(mock.patch.object(self.plugin, "data_path", data_dir))
                        stack.enter_context(
                            mock.patch.object(self.plugin, "images_path", images_dir)
                        )
                        stack.enter_context(mock.patch.object(self.plugin, "RANDOM_BG", False))
                        stack.enter_context(
                            mock.patch.object(self.plugin.Image, "open", side_effect=tracked_open)
                        )
                        stack.enter_context(
                            mock.patch.object(
                                self.plugin, "get_random_pic", side_effect=fake_random_pic
                            )
                        )
                        stack.enter_context(
                            mock.patch.object(
                                self.plugin, "get_image_services", side_effect=fake_render
                            )
                        )
                        self._run_lssv(session)

                    self.assertEqual(len(session.sent), 1)
                    self.plugin.hoshino.logger.error.assert_called_once()
                    fallback_close_spy.assert_called_once()

    def test_send_image_lssv_explicitly_closes_sv_image_on_success_and_encode_error(self):
        for label, fail_encode in (("success", False), ("encode_error", True)):
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp_root:
                    data_dir, images_dir, _ = self._prepare_temp_env(tmp_root, previous_data={})
                    rendered_img = Image.new("RGBA", (64, 64), (10, 20, 30, 255))
                    sv_close_spy = mock.MagicMock(side_effect=rendered_img.close)
                    rendered_img.close = sv_close_spy

                    async def fake_render(image, group_id, sv_list, width, height):
                        return rendered_img

                    session = _FakeSession(self.group_id)
                    with contextlib.ExitStack() as stack:
                        stack.enter_context(mock.patch.object(self.plugin, "data_path", data_dir))
                        stack.enter_context(
                            mock.patch.object(self.plugin, "images_path", images_dir)
                        )
                        stack.enter_context(mock.patch.object(self.plugin, "RANDOM_BG", False))
                        stack.enter_context(
                            mock.patch.object(
                                self.plugin, "get_image_services", side_effect=fake_render
                            )
                        )
                        if fail_encode:
                            stack.enter_context(
                                mock.patch.object(
                                    self.plugin,
                                    "image_to_jpeg_bytes",
                                    side_effect=OSError("模拟编码失败"),
                                )
                            )
                            with self.assertRaises(OSError):
                                self._run_lssv(session)
                        else:
                            self._run_lssv(session)

                    sv_close_spy.assert_called_once()

    def test_write_file_atomic_creates_dir_and_cleans_tmp_on_replace_error(self):
        with tempfile.TemporaryDirectory() as tmp_root:
            nested_dir = os.path.join(tmp_root, "新目录 含空格", "子目录 图片")
            target_path = os.path.join(nested_dir, "config100.jpg")
            payload = _make_jpeg_bytes(color=(90, 90, 200))

            self.plugin._write_file_atomic(target_path, payload)
            with open(target_path, "rb") as f:
                self.assertEqual(f.read(), payload)
            self.assertEqual([n for n in os.listdir(nested_dir) if n.startswith(".tmp_")], [])

            new_payload = _make_jpeg_bytes(color=(10, 200, 10))
            with mock.patch.object(self.plugin.os, "replace", side_effect=OSError("模拟替换失败")):
                with self.assertRaises(OSError):
                    self.plugin._write_file_atomic(target_path, new_payload)

            with open(target_path, "rb") as f:
                self.assertEqual(f.read(), payload)
            self.assertEqual([n for n in os.listdir(nested_dir) if n.startswith(".tmp_")], [])


if __name__ == "__main__":
    unittest.main()
