#!/usr/bin/env python3
"""WatchBot <-> Meta Muse One-Time BLE Pairing Helper for macOS (CoreBluetooth).

Lets you try one-time BLE pairing directly on Mac Studio / MacBook without
needing a Raspberry Pi, and exports a single ``muse_pairing_bundle.json``
(chmod 600) for one-click upload in WatchBot Web Console.

Setup on macOS (fastest, with uv):
  uv run --python 3.12 \
    --with pyobjc-framework-CoreBluetooth \
    --with certifi \
    --with "musegadget @ git+https://github.com/facebookincubator/muse-gadget-sdk.git#subdirectory=linux" \
    scripts/muse-pair-macos.py --sdk-token mgst_...

Note on macOS CoreBluetooth:
  Apple's CBPeripheralManager API only permits advertising LocalName and
  ServiceUUIDs (it does not allow custom ManufacturerData 0xFFFF). If your
  version of the Muse mobile app discovers the gadget by Service UUID, pairing
  will complete right here on Mac! If the Muse app filters strictly on
  ManufacturerData and does not show ``MuseGadgetXXXXXX``, use the Raspberry Pi
  helper ``scripts/muse-pair-linux.sh`` instead (takes ~30 seconds, one-time).
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import threading
import time
import uuid
from pathlib import Path

SERVICE_UUID = "7fdd3d1c-38ea-46cf-8b46-314ecf5f240c"
RX_UUID = "4d593029-28a2-4a6e-a1f0-3c2d5e8f9b01"
TX_UUID = "d75dc4ca-7b2b-4e9c-8f0a-1d2e3f4a5b6c"


def export_from_dir(state_dir: Path, output_path: Path, sdk_token: str) -> None:
    pairing_file = state_dir / "pairing.json"
    identity_file = state_dir / "identity.json"
    sdk_file = state_dir / "sdk_token"
    if not pairing_file.exists():
        raise SystemExit(f"❌ {pairing_file} was not found")
    pairing = json.loads(pairing_file.read_text(encoding="utf-8"))
    identity = json.loads(identity_file.read_text(encoding="utf-8")) if identity_file.exists() else {}
    tok = sdk_token.strip() or (sdk_file.read_text(encoding="utf-8").strip() if sdk_file.exists() else "")
    bundle = {
        "format": "watchbot-muse-bundle-v1",
        "pairing": pairing,
        "identity": identity,
        "sdk_token": tok,
    }
    output_path.write_text(json.dumps(bundle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if os.name == "posix":
        os.chmod(output_path, 0o600)
    print(f"✅ Created {output_path} (permissions 600)")


def run_macos_ble_pairing(sdk_token: str, output_path: Path, timeout_s: int) -> int:
    if sys.platform != "darwin":
        print("❌ This Bluetooth pairing only works on macOS. On Linux, use scripts/muse-pair-linux.sh, or package an existing folder with --from-dir.")
        return 2
    try:
        import CoreBluetooth  # type: ignore
        import Foundation  # type: ignore
        import objc  # type: ignore
    except ImportError:
        print(
            "❌ The CoreBluetooth package for macOS is not installed. Run this first:\n"
            "  python3 -m venv /tmp/muse-pair-venv\n"
            '  /tmp/muse-pair-venv/bin/pip install pyobjc-framework-CoreBluetooth '
            '"git+https://github.com/facebookincubator/muse-gadget-sdk.git#subdirectory=linux"\n'
            "  /tmp/muse-pair-venv/bin/python scripts/muse-pair-macos.py --sdk-token mgst_..."
        )
        return 2
    try:
        from musegadget import __version__ as mg_version
        from musegadget import muse_api, tls
        from musegadget.ble_framing import CHUNK_STAGGER_S, MAX_PACKET_BYTES
        from musegadget.ble_setup import ProvisionFailed, SetupController
        from musegadget.identity import Identity, generate_mac
        from musegadget.pairing import PairingSession
    except ImportError:
        print(
            "❌ The musegadget package is not installed. Run this first:\n"
            '  pip install "git+https://github.com/facebookincubator/muse-gadget-sdk.git#subdirectory=linux"'
        )
        return 2

    # Ensure TLS context works on macOS standalone Python (e.g. uv python-build-standalone)
    try:
        tls.client_context()
    except Exception:
        import ssl

        cafile = None
        try:
            import certifi  # type: ignore

            cafile = certifi.where()
        except Exception:
            pass
        if cafile:
            tls._context = ssl.create_default_context(cafile=cafile)
        else:
            tls._context = ssl.create_default_context()

    ident = Identity(generate_mac())
    ble_name = ident.ble_name

    class _OnlineNetwork:
        @staticmethod
        def is_online() -> bool:
            return True

        @staticmethod
        def current_connection_entry() -> dict:
            return {"ssid": "Use current connection", "rssi": -40, "secure": False}

    saved_bundle: dict = {}
    completed = threading.Event()
    stop_flag = threading.Event()

    def _provision(credentials, commit) -> None:
        api_url_v2 = credentials.api_url_v2 if credentials.api_url_v2.startswith("https://") else ""
        vms, status = muse_api.fetch_vms_with_status(
            credentials.access_token,
            muse_api.api_root(api_url_v2),
        )
        if not vms:
            print(f"⚠️  The Muse token was not accepted (HTTP {status}, {len(vms)} VMs)")
            raise ProvisionFailed("auth_failed")
        record = {
            "access_token": credentials.access_token,
            "refresh_token": credentials.refresh_token,
            "token_type": "device",
            "username": credentials.username,
            "api_url": credentials.api_url if credentials.api_url.startswith("https://") else "",
            "api_url_v2": api_url_v2,
            "noise_host": credentials.noise_host,
            "access_token_saved_at": int(time.time()),
            "node_id": ident.setup_node_id,
        }
        pref = getattr(credentials, "preferred_vm_id", "")
        if pref:
            record["preferred_vm_id"] = pref

        def _save() -> bool:
            saved_bundle.update(
                {
                    "format": "watchbot-muse-bundle-v1",
                    "pairing": record,
                    "identity": {
                        "device_id": ident.device_id,
                        "mac": ident.mac,
                        "setup_node_id": ident.setup_node_id,
                        "ble_name": ident.ble_name,
                    },
                    "sdk_token": sdk_token,
                }
            )
            output_path.write_text(json.dumps(saved_bundle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.chmod(output_path, 0o600)
            return True

        if not commit(_save):
            raise ProvisionFailed("error_storage")

    controller_box: list[SetupController | None] = [None]

    class _PeripheralDelegate(Foundation.NSObject):
        def init(self):
            self = objc.super(_PeripheralDelegate, self).init()
            if self is None:
                return None
            self.manager = None
            self.tx_char = None
            self.central = None
            self.ready_to_send = threading.Event()
            self.ready_to_send.set()
            return self

        def peripheralManagerDidUpdateState_(self, peripheral):
            state = peripheral.state()
            if state == CoreBluetooth.CBManagerStatePoweredOn:
                svc_uuid = CoreBluetooth.CBUUID.UUIDWithString_(SERVICE_UUID)
                rx_uuid = CoreBluetooth.CBUUID.UUIDWithString_(RX_UUID)
                tx_uuid = CoreBluetooth.CBUUID.UUIDWithString_(TX_UUID)
                rx_props = (
                    CoreBluetooth.CBCharacteristicPropertyWrite
                    | CoreBluetooth.CBCharacteristicPropertyWriteWithoutResponse
                )
                rx_char = CoreBluetooth.CBMutableCharacteristic.alloc().initWithType_properties_value_permissions_(
                    rx_uuid, rx_props, None, CoreBluetooth.CBAttributePermissionsWriteable
                )
                tx_char = CoreBluetooth.CBMutableCharacteristic.alloc().initWithType_properties_value_permissions_(
                    tx_uuid,
                    CoreBluetooth.CBCharacteristicPropertyNotify,
                    None,
                    CoreBluetooth.CBAttributePermissionsReadable,
                )
                self.tx_char = tx_char
                svc = CoreBluetooth.CBMutableService.alloc().initWithType_primary_(svc_uuid, True)
                svc.setCharacteristics_([rx_char, tx_char])
                peripheral.addService_(svc)
                peripheral.startAdvertising_(
                    {
                        CoreBluetooth.CBAdvertisementDataLocalNameKey: ble_name,
                        CoreBluetooth.CBAdvertisementDataServiceUUIDsKey: [svc_uuid],
                    }
                )
                print(f"📡 This Mac can now be found over Bluetooth as {ble_name} (node_id: {ident.setup_node_id})")
                print("📱 In the Muse app on your phone: Settings > Devices > Developer mode > turn on Allow community devices")
                print(f"   Then tap Add Device (+) and choose {ble_name}. In the Wi-Fi step, choose \"Use current connection\".")
                print("   (If the name does not appear within 30 seconds, this version of the Muse app only accepts devices that send ManufacturerData. Run scripts/muse-pair-linux.sh on a Linux device instead.)")
            elif state in (CoreBluetooth.CBManagerStateUnauthorized, CoreBluetooth.CBManagerStatePoweredOff):
                print("❌ Bluetooth is off, or the terminal is not allowed to use it. Check System Settings → Privacy & Security → Bluetooth.")
                stop_flag.set()

        def peripheralManager_central_didSubscribeToCharacteristic_(self, peripheral, central, characteristic):
            self.central = central
            print("🔗 The phone is connected. Setting up encryption…")

        def peripheralManager_central_didUnsubscribeFromCharacteristic_(self, peripheral, central, characteristic):
            self.central = None
            ctrl = controller_box[0]
            if ctrl is not None:
                ctrl.on_disconnect()

        def peripheralManager_didReceiveWriteRequests_(self, peripheral, requests):
            ctrl = controller_box[0]
            for req in requests:
                raw = bytes(req.value()) if req.value() is not None else b""
                if ctrl is not None and raw:
                    ctrl.on_write(raw)
                peripheral.respondToRequest_withResult_(req, CoreBluetooth.CBATTErrorSuccess)

        def peripheralManagerIsReadyToUpdateSubscribers_(self, peripheral):
            self.ready_to_send.set()

    delegate = _PeripheralDelegate.alloc().init()
    manager = CoreBluetooth.CBPeripheralManager.alloc().initWithDelegate_queue_(delegate, None)
    delegate.manager = manager

    class _CoreBluetoothTransport:
        def send_packets(self, packets: list[bytes]) -> None:
            for pkt in packets:
                ns_data = Foundation.NSData.dataWithBytes_length_(pkt, len(pkt))
                for _ in range(40):
                    ok = manager.updateValue_forCharacteristic_onSubscribedCentrals_(ns_data, delegate.tx_char, None)
                    if ok:
                        break
                    delegate.ready_to_send.clear()
                    delegate.ready_to_send.wait(timeout=0.1)
                time.sleep(CHUNK_STAGGER_S)

        def mtu(self) -> int:
            if delegate.central is not None:
                try:
                    return int(delegate.central.maximumUpdateValueLength()) + 3
                except Exception:
                    pass
            return MAX_PACKET_BYTES + 3

        def disconnect(self, delay: float) -> None:
            time.sleep(max(0.0, delay))
            manager.stopAdvertising()

    pairing_session = PairingSession(
        node_id=ident.setup_node_id,
        device_id=ident.device_id,
        mac=ident.mac,
        firmware_version=mg_version,
        sdk_token=sdk_token,
    )

    def _on_complete() -> None:
        if not completed.is_set():
            completed.set()
            threading.Timer(1.5, stop_flag.set).start()

    ctrl = SetupController(
        pairing=pairing_session,
        identity=ident,
        version=mg_version,
        transport=_CoreBluetoothTransport(),
        network=_OnlineNetwork(),
        provision=_provision,
        on_complete=_on_complete,
    )
    controller_box[0] = ctrl
    ctrl.start()

    deadline = time.monotonic() + timeout_s
    run_loop = Foundation.NSRunLoop.currentRunLoop()
    try:
        while not stop_flag.is_set() and time.monotonic() < deadline:
            run_loop.runUntilDate_(Foundation.NSDate.dateWithTimeIntervalSinceNow_(0.15))
    except KeyboardInterrupt:
        print("\nPairing canceled.")
    finally:
        manager.stopAdvertising()
        ctrl.stop()

    if completed.is_set() and output_path.exists():
        print(f"\n🎉 Paired. Created {output_path} (permissions 600)")
        print("Next: in the WatchBot web console, go to Settings → Chat models → Add model → Meta Muse (beta). After you create it, select \"Import credentials\" and choose this file. Delete the file once it is imported.")
        return 0
    print("\n⚠️ Pairing did not finish (timed out or stopped). If the Muse app cannot find this Mac, run scripts/muse-pair-linux.sh on a Linux device instead.")
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description="WatchBot <-> Meta Muse One-Time Pairing Helper")
    parser.add_argument("--sdk-token", default=os.environ.get("MUSE_SDK_TOKEN", ""), help="Muse SDK token (mgst_...)")
    parser.add_argument("--output", "-o", default="muse_pairing_bundle.json", help="Output bundle JSON path")
    parser.add_argument("--timeout", type=int, default=300, help="Pairing window timeout in seconds (default 300)")
    parser.add_argument("--from-dir", default="", help="Package existing /var/lib/musegadget dir instead of BLE pairing")
    args = parser.parse_args()

    out_path = Path(args.output).resolve()
    if args.from_dir:
        export_from_dir(Path(args.from_dir), out_path, args.sdk_token)
        return 0

    tok = args.sdk_token.strip()
    if not tok:
        print("Get an SDK token (mgst_...) at https://gadgets.muse.ai/settings/sdk-tokens")
        tok = input("Paste your SDK token: ").strip()
    if not tok:
        print("❌ No SDK token.", file=sys.stderr)
        return 1
    return run_macos_ble_pairing(tok, out_path, args.timeout)


if __name__ == "__main__":
    raise SystemExit(main())
