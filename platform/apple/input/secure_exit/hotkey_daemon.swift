// hotkey_daemon.swift — 全局热键监听（默认 Shift + Delete）→ 拉起独立密码对话框 → 校验 0000 → 卸载热键退出
// 编译: swiftc -O AuthCore.swift hotkey_daemon.swift -o hotkey_daemon -framework Carbon -framework CryptoKit
import Foundation
import Carbon
import CryptoKit
import Darwin
import AppKit

func out(_ s: String) {
    print(s)
    fflush(stdout)
}

func resolveExecutablePath() -> String {
    let arg = CommandLine.arguments[0]
    return arg.hasPrefix("/") ? arg : FileManager.default.currentDirectoryPath + "/" + arg
}

var gDaemon: HotkeyDaemon?
var gHotKeyRef: EventHotKeyRef?
var gHandlerRef: EventHandlerRef?

func parseHotkeySpec(_ spec: String) -> (keyCode: UInt32, modifiers: UInt32, normalized: String)? {
    let parts = spec.lowercased().split(separator: "+").map { String($0).trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
    guard let keyToken = parts.last else { return nil }
    var mods: UInt32 = 0
    for token in parts.dropLast() {
        switch token {
        case "ctrl", "control": mods |= UInt32(controlKey)
        case "alt", "option": mods |= UInt32(optionKey)
        case "shift": mods |= UInt32(shiftKey)
        case "cmd", "command", "meta", "win", "windows", "super": mods |= UInt32(cmdKey)
        default: return nil
        }
    }
    let keyMap: [String: Int] = [
        "delete": kVK_Delete, "backspace": kVK_Delete, "return": kVK_Return, "enter": kVK_Return,
        "escape": kVK_Escape, "esc": kVK_Escape, "space": kVK_Space, "tab": kVK_Tab,
        "a": kVK_ANSI_A, "b": kVK_ANSI_B, "c": kVK_ANSI_C, "d": kVK_ANSI_D, "e": kVK_ANSI_E,
        "f": kVK_ANSI_F, "g": kVK_ANSI_G, "h": kVK_ANSI_H, "i": kVK_ANSI_I, "j": kVK_ANSI_J,
        "k": kVK_ANSI_K, "l": kVK_ANSI_L, "m": kVK_ANSI_M, "n": kVK_ANSI_N, "o": kVK_ANSI_O,
        "p": kVK_ANSI_P, "q": kVK_ANSI_Q, "r": kVK_ANSI_R, "s": kVK_ANSI_S, "t": kVK_ANSI_T,
        "u": kVK_ANSI_U, "v": kVK_ANSI_V, "w": kVK_ANSI_W, "x": kVK_ANSI_X, "y": kVK_ANSI_Y,
        "z": kVK_ANSI_Z,
        "0": kVK_ANSI_0, "1": kVK_ANSI_1, "2": kVK_ANSI_2, "3": kVK_ANSI_3, "4": kVK_ANSI_4,
        "5": kVK_ANSI_5, "6": kVK_ANSI_6, "7": kVK_ANSI_7, "8": kVK_ANSI_8, "9": kVK_ANSI_9,
        "f1": kVK_F1, "f2": kVK_F2, "f3": kVK_F3, "f4": kVK_F4, "f5": kVK_F5, "f6": kVK_F6,
        "f7": kVK_F7, "f8": kVK_F8, "f9": kVK_F9, "f10": kVK_F10, "f11": kVK_F11, "f12": kVK_F12,
        "=": kVK_ANSI_Equal, "-": kVK_ANSI_Minus, "]": kVK_ANSI_RightBracket, "[": kVK_ANSI_LeftBracket,
        "'": kVK_ANSI_Quote, ";": kVK_ANSI_Semicolon, "\\": kVK_ANSI_Backslash, ",": kVK_ANSI_Comma,
        "/": kVK_ANSI_Slash, ".": kVK_ANSI_Period, "`": kVK_ANSI_Grave,
    ]
    guard let code = keyMap[keyToken] else { return nil }
    return (UInt32(code), mods, parts.joined(separator: "+"))
}

func hotkeyCarbonCallback(_ nextHandler: EventHandlerCallRef?, _ event: EventRef?, _ userData: UnsafeMutableRawPointer?) -> OSStatus {
    var hkID = EventHotKeyID()
    let err = GetEventParameter(event, EventParamName(kEventParamDirectObject), EventParamType(typeEventHotKeyID),
                                nil, MemoryLayout<EventHotKeyID>.size, nil, &hkID)
    out("HOTKEY_EVENT carbon signature=0x\(String(hkID.signature, radix: 16)) id=\(hkID.id) err=\(err)")
    gDaemon?.handleHotkey(trigger: "carbon-hotkey")
    return noErr
}

final class HotkeyDaemon {
    let cfg: AuthConfig
    let autoPin: String?
    let dialogTimeout: Double
    let exitOnFailure: Bool
    let tracker: FailureTracker
    let hotkeyKeyCode: UInt32
    let hotkeyModifiers: UInt32
    let hotkeySpec: String

    init(cfg: AuthConfig, autoPin: String?, dialogTimeout: Double, exitOnFailure: Bool, hotkeyKeyCode: UInt32, hotkeyModifiers: UInt32, hotkeySpec: String) {
        self.cfg = cfg
        self.autoPin = autoPin
        self.dialogTimeout = dialogTimeout
        self.exitOnFailure = exitOnFailure
        self.tracker = FailureTracker(limit: cfg.failLimit, lockSeconds: cfg.lockSeconds)
        self.hotkeyKeyCode = hotkeyKeyCode
        self.hotkeyModifiers = hotkeyModifiers
        self.hotkeySpec = hotkeySpec
    }

    func registerHotkey() -> OSStatus {
        var eventType = EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyPressed))
        let hStatus = InstallEventHandler(GetApplicationEventTarget(), hotkeyCarbonCallback, 1, &eventType, nil, &gHandlerRef)
        guard hStatus == noErr else { return hStatus }
        let hotKeyID = EventHotKeyID(signature: 0x5653494D, id: 1) // 'VSIM'
        let status = RegisterEventHotKey(hotkeyKeyCode, hotkeyModifiers, hotKeyID, GetApplicationEventTarget(), 0, &gHotKeyRef)
        return status
    }

    func cleanup() {
        if let hk = gHotKeyRef {
            let s = UnregisterEventHotKey(hk)
            out("HOTKEY_UNREGISTERED status=\(s)")
            gHotKeyRef = nil
        }
        if let h = gHandlerRef {
            let s = RemoveEventHandler(h)
            out("HANDLER_REMOVED status=\(s)")
            gHandlerRef = nil
        }
    }

    func handleHotkey(trigger: String) {
        if tracker.isLocked() {
            out("HOTKEY_IGNORED locked_remaining=\(String(format: "%.1f", tracker.remainingLockSeconds()))s")
            return
        }
        out("HOTKEY_TRIGGERED trigger=\(trigger) hotkey=\(hotkeySpec) -> launching independent password_dialog process")
        let exeURL = URL(fileURLWithPath: resolveExecutablePath())
        let dirURL = exeURL.deletingLastPathComponent()
        let dialogURL = dirURL.appendingPathComponent("password_dialog")

        let p = Process()
        p.executableURL = dialogURL
        var args: [String] = ["--timeout", String(format: "%.1f", dialogTimeout)]
        if let ap = autoPin { args += ["--auto-pin", ap] }
        p.arguments = args
        p.currentDirectoryURL = dirURL
        do {
            try p.run()
            p.waitUntilExit()
            let rc = p.terminationStatus
            out("DIALOG_EXIT code=\(rc)")
            if rc == 0 {
                out("PASSWORD_OK pin_verified_uninstalling_handlers_and_restoring_input")
                cleanup()
                out("EXIT_CONFIRMED force_exit_complete")
                exit(0)
            } else if rc == 2 {
                let locked = tracker.recordFailure()
                if locked {
                    out("PASSWORD_WRONG FAIL_COUNT=\(tracker.failLimit) LOCKED seconds=\(Int(cfg.lockSeconds))")
                } else {
                    out("PASSWORD_WRONG FAIL_COUNT=\(tracker.failures) limit=\(cfg.failLimit)")
                }
                if exitOnFailure {
                    cleanup()
                    out("SELFTEST_WRONG_PIN_HANDLED staying_active_in_production")
                    exit(3)
                } else {
                    out("STAYING_ACTIVE wrong_pin_interception_remains_active hotkey_still_armed")
                }
            } else {
                out("DIALOG_CANCELLED_OR_TIMEOUT code=\(rc) staying_active")
                if exitOnFailure {
                    cleanup()
                    exit(4)
                }
            }
        } catch {
            out("DIALOG_LAUNCH_FAILED \(error)")
            if exitOnFailure { exit(5) }
        }
    }
}

func runUnitTest() -> Never {
    var failures = 0
    func chk(_ cond: Bool, _ name: String, _ detail: String) {
        if cond { out("PASS  \(name)  \(detail)") } else { failures += 1; out("FAIL  \(name)  \(detail)") }
    }
    let cfg = AuthCore.loadConfig()
    chk(cfg != nil, "auth_config_loaded", "path=\(AuthCore.authFilePath)")
    guard let cfg = cfg else { out("RESULT: FAIL"); exit(1) }
    chk(cfg.passwordLength == 4 && cfg.hotkey == "shift+delete", "config_password_length_4_hotkey_shift_delete", "len=\(cfg.passwordLength) hotkey=\(cfg.hotkey)")
    chk(AuthCore.verifyPin("0000") == true, "verify_pin_0000", "correct PIN accepted")
    chk(AuthCore.verifyPin("1234") == false, "verify_pin_1234_rejected", "wrong PIN rejected")
    chk(AuthCore.verifyPin("000") == false, "verify_pin_3digits_rejected", "format length enforced")
    chk(AuthCore.verifyPin("00000") == false, "verify_pin_5digits_rejected", "format length enforced")
    chk(AuthCore.verifyPin("abcd") == false, "verify_pin_nondigit_rejected", "format digits enforced")
    let punctuationHotkey = parseHotkeySpec("ctrl+]")
    chk(punctuationHotkey?.keyCode == UInt32(kVK_ANSI_RightBracket), "hotkey_punctuation_key_supported", "ctrl+] maps to right bracket")
    let superHotkey = parseHotkeySpec("super+shift+q")
    chk(superHotkey?.modifiers == (UInt32(cmdKey) | UInt32(shiftKey)), "hotkey_super_alias_supported", "super+shift+q maps to cmd+shift+q")

    let t0 = Date(timeIntervalSince1970: 1000000)
    let tracker = FailureTracker(limit: cfg.failLimit, lockSeconds: cfg.lockSeconds)
    var lockedTriggered = false
    for i in 1...4 {
        let l = tracker.recordFailure(now: t0)
        chk(!l, "failure_\(i)_below_limit_not_locked", "failures=\(tracker.failures)")
    }
    lockedTriggered = tracker.recordFailure(now: t0)
    chk(lockedTriggered && tracker.isLocked(now: t0), "failure_5_triggers_lockout_60s", "lockedUntil=+\(Int(cfg.lockSeconds))s")
    let rem = tracker.remainingLockSeconds(now: t0.addingTimeInterval(10))
    chk(abs(rem - (cfg.lockSeconds - 10)) < 1.0, "lock_countdown", "remaining@+10s=\(String(format: "%.1f", rem))s")
    chk(tracker.isLocked(now: t0.addingTimeInterval(30)), "still_locked_at_30s", "locked")
    chk(!tracker.isLocked(now: t0.addingTimeInterval(61)), "unlocked_after_60s", "unlocked")
    chk(AuthCore.verifyPin("0000") == true, "verify_still_works_after_unlock", "ok")

    out("RESULT: \(failures == 0 ? "PASS" : "FAIL") (failures=\(failures))")
    exit(failures == 0 ? 0 : 1)
}

@main
struct HotkeyDaemonMain {
    static func main() {
        var registerOnly = false
        var duration = 1.5
        var selfTest = false
        var unitTest = false
        var autoPin: String? = nil
        var dialogTimeout = 15.0
        var exitOnFailure = false
        var hotkeySpecArg: String? = nil
        let args = CommandLine.arguments
        var i = 1
        while i < args.count {
            switch args[i] {
            case "--register-only": registerOnly = true
            case "--duration": if i + 1 < args.count, let v = Double(args[i + 1]) { duration = v; i += 1 }
            case "--self-test": selfTest = true
            case "--unit-test": unitTest = true
            case "--auto-pin": if i + 1 < args.count { autoPin = args[i + 1]; i += 1 }
            case "--dialog-timeout": if i + 1 < args.count, let v = Double(args[i + 1]) { dialogTimeout = v; i += 1 }
            case "--hotkey": if i + 1 < args.count { hotkeySpecArg = args[i + 1]; i += 1 }
            case "--exit-on-failure": exitOnFailure = true
            default: break
            }
            i += 1
        }

        if unitTest { runUnitTest() }

        guard let cfg = AuthCore.loadConfig() else {
            out("ERROR auth.json not found: \(AuthCore.authFilePath)")
            exit(2)
        }
        let spec = hotkeySpecArg ?? cfg.hotkey
        guard let parsedHotkey = parseHotkeySpec(spec) else {
            out("ERROR invalid hotkey specification: \(spec)")
            exit(2)
        }
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        app.finishLaunching()
        out("=== Test 05: 全局热键 \(parsedHotkey.normalized) + 4位密码退出 ===")
        out("CONFIG hotkey=\(parsedHotkey.normalized) keyCode=\(parsedHotkey.keyCode) modifiers=0x\(String(parsedHotkey.modifiers, radix: 16)) password_length=\(cfg.passwordLength) fail_limit=\(cfg.failLimit) lock_seconds=\(Int(cfg.lockSeconds))")
        let daemon = HotkeyDaemon(cfg: cfg, autoPin: autoPin, dialogTimeout: dialogTimeout, exitOnFailure: exitOnFailure, hotkeyKeyCode: parsedHotkey.keyCode, hotkeyModifiers: parsedHotkey.modifiers, hotkeySpec: parsedHotkey.normalized)
        gDaemon = daemon

        let status = daemon.registerHotkey()
        if status != noErr || gHotKeyRef == nil {
            out("HOTKEY_REGISTER_FAILED status=\(status)")
            out("RESULT: FAIL")
            exit(3)
        }
        out("HOTKEY_REGISTERED ok key=\(parsedHotkey.normalized) keyCode=\(parsedHotkey.keyCode) modifiers=0x\(String(parsedHotkey.modifiers, radix: 16)) status=\(status)")

        let heartbeat = Timer(timeInterval: 1.0, repeats: true) { _ in
            out("HEARTBEAT hotkey_daemon")
        }
        RunLoop.current.add(heartbeat, forMode: .common)

        signal(SIGINT, SIG_IGN)
        signal(SIGTERM, SIG_IGN)
        let sigSources = [SIGINT, SIGTERM].map { sig in
            let src = DispatchSource.makeSignalSource(signal: sig, queue: .main)
            src.setEventHandler {
                out("SIGNAL_RECEIVED \(sig) -> unregister hotkey and exit")
                daemon.cleanup()
                exit(0)
            }
            src.resume()
            return src
        }
        _ = sigSources

        if registerOnly {
            out("REGISTER_ONLY holding registration for \(duration)s...")
            DispatchQueue.main.asyncAfter(deadline: .now() + duration) {
                out("HOTKEY_HELD duration=\(duration)s still_registered=\(gHotKeyRef != nil)")
                daemon.cleanup()
                out("RESULT: PASS")
                exit(0)
            }
            app.run()
        } else if selfTest {
            out("SELF_TEST scheduling simulated hotkey callback in 0.4s (auto_pin=\(autoPin != nil ? "YES" : "NO"), dialog_timeout=\(dialogTimeout)s, exit_on_failure=\(exitOnFailure))")
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) {
                daemon.handleHotkey(trigger: "self-test")
            }
            app.run()
        } else {
            out("READY hotkey=\(parsedHotkey.normalized) press it to open the independent password dialog; SIGTERM/SIGINT unregisters and exits")
            app.run()
        }
        daemon.cleanup()
    }
}
