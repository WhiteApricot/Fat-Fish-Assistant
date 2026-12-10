import base64
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from fat_fish.external_platform.dsh_model_broker import ModelBroker, model_payload
from fat_fish.external_platform.dsh_runtime_profile import profile_settings
from fat_fish.external_platform.dsh_stdio import DshProtocolError
from fat_fish.external_platform.dsh_windows import _NativeStdio, _PinnedInstallation


class WindowsDshTests(unittest.IsolatedAsyncioTestCase):
    def test_profile_requires_native_package_pin_and_rejects_wsl_settings(self):
        data = {"version": 1, "enabled": True, "runtime": "windows", "launcher": "C:/App/DeepSeek Harness.exe",
                "sha256": "a" * 64, "asar_sha256": "b" * 64}
        with tempfile.TemporaryDirectory() as path:
            profile = Path(path) / "ffa-dsh-runtime.json"
            profile.write_text(json.dumps(data))
            self.assertEqual(profile_settings(path, "win32")["FFA_DSH_WINDOWS_ASAR_SHA256"], "b" * 64)
            with self.assertRaises(ValueError):
                profile_settings(path, "linux")
            profile.write_text(json.dumps({**data, "wsl_distro": "Ubuntu"}))
            with self.assertRaises(ValueError):
                profile_settings(path, "win32")

    def test_verified_packages_are_reused_until_identity_changes(self):
        install = _PinnedInstallation()
        with tempfile.TemporaryDirectory() as path:
            payload = Path(path) / "app.asar"
            payload.write_bytes(b"pinned")
            digest = hashlib.sha256(b"pinned").hexdigest()
            with patch("hashlib.file_digest", wraps=hashlib.file_digest) as hash_file:
                install.admit(payload, digest)
                install.admit(payload, digest)
                self.assertEqual(hash_file.call_count, 1)
                payload.write_bytes(b"replacement")
                with self.assertRaisesRegex(ValueError, "integrity"):
                    install.admit(payload, digest)
                self.assertEqual(hash_file.call_count, 2)

    @staticmethod
    def frame(number=1, **fields):
        body = {"model": "deepseek-v4-flash", "stream": True, "system": "public input",
                "messages": [{"role": "user", "content": "public evidence"}], **fields}
        return {"id": f"ffa-model:{number}", "method": "ffa/model", "params": {"body": json.dumps(body)}}

    async def test_model_bridge_is_text_only_and_rechecks_lease(self):
        authorized = AsyncMock(return_value=True)
        uploaded = []

        def fake_https(payload, _key):
            uploaded.append(json.loads(payload))
            return 200, b"data: [DONE]\n"

        broker = ModelBroker("fixture", authorized, send=fake_https)
        transport = _NativeStdio(object(), broker, cwd="fixture", timeout=25)
        frame = self.frame(arbitrary_url="https://not-allowed.invalid/", max_tokens=100000)
        with self.assertRaises(DshProtocolError):
            await transport._relay(frame)
        transport._model_active = True
        receipt = await transport._relay(frame)
        self.assertEqual(base64.b64decode(receipt["body"]), b"data: [DONE]\n")
        self.assertEqual(uploaded[0]["max_tokens"], 4096)
        self.assertNotIn("arbitrary_url", uploaded[0])
        with self.assertRaises(PermissionError):
            await transport._relay(frame)
        with self.assertRaises(DshProtocolError):
            await transport._relay(self.frame(2, tools=[{"name": "exec"}]))
        authorized.return_value = False
        with self.assertRaises(PermissionError):
            await transport._relay(self.frame(2))
        self.assertEqual(len(uploaded), 1)

    def test_model_bridge_rejects_binary_blocks(self):
        frame = self.frame(messages=[{"role": "user", "content": [{"type": "image", "source": "private"}]}])
        with self.assertRaisesRegex(ValueError, "content"):
            model_payload(frame["params"]["body"])
