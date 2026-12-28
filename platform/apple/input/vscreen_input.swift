// vscreen_input.swift — Production Apple input adapter (TCC probe, mouse/key injection, interception, Secure Input guard)
// Modes:
//   --probe                                                      Report TCC & Secure Input state (JSON)
//   --position                                                   Report current global pointer position (JSON)
//   --move <x> <y>                                               Move cursor via CGWarpMouseCursorPosition + mouseMoved event
//   --click <x> <y> [--button left|right] [--target-pid <pid>]   Click at (x, y); restores original cursor unless --no-restore
//   --wheel <delta_y> [--wheel-x <delta_x>] [--target-pid <pid>] Inject wheel notches (positive y = up, positive x = right)
//   --type-unicode <text> [--target-pid <pid>]                   Inject Unicode characters via CGEventPost / CGEventPostToPid
//   --type-ascii <text> [--delay-ms N] [--target-pid <pid>]      Inject ASCII text as physical key codes (for Wubi/English IME input)
//   --combo <k1,k2,...> [--target-pid <pid>]                     Inject a key combination such as Ctrl,C
//   --key-code <code> [--down|--up] [--target-pid]               Inject single virtual key event
//   --mouse-path-file <json> [--drag] [--target-pid <pid>]       Replay [[x,y,delay_ms],...] as mouseMoved or left-drag path
//   --intercept [--mode mouse|keyboard|both] [--hotkey-code N]   Consume physical input via active CGEventTap and emit JSONL events
//               [--hotkey-shift 0|1] [--parent-pid <pid>] [--max-seconds N]
// Compile:
//   swiftc -O vscreen_input.swift -o vscreen_input -framework AppKit -framework CoreGraphics -framework Carbon -framework ApplicationServices

import Foundation
import AppKit
import CoreGraphics
import Carbon
import ApplicationServices
import Darwin

let kInjectedMagic: Int64 = 0x56534352  // 'VSCR' marker on synthetic events so active intercept passes them through

func emitJSON(_ dict: [String: Any]) {
    if let data = try? JSONSerialization.data(withJSONObject: dict, options: []),
       let text = String(data: data, encoding: .utf8) {
        print(text)
        fflush(stdout)
    }
}

func argValue(_ name: String, in args: [String]) -> String? {
    guard let idx = args.firstIndex(of: name), idx + 1 < args.count else { return nil }
    return args[idx + 1]
}

func checkFrontmostSafety(targetPid: pid_t?) -> Bool {
    guard let pid = targetPid else { return true }
    guard let front = NSWorkspace.shared.frontmostApplication else { return false }
    return front.processIdentifier == pid
}

typealias KeySpec = (code: CGKeyCode, shift: Bool)

let asciiKeyMap: [Character: KeySpec] = [
    "a": (0, false), "s": (1, false), "d": (2, false), "f": (3, false), "h": (4, false),
    "g": (5, false), "z": (6, false), "x": (7, false), "c": (8, false), "v": (9, false),
    "b": (11, false), "q": (12, false), "w": (13, false), "e": (14, false), "r": (15, false),
    "y": (16, false), "t": (17, false), "1": (18, false), "2": (19, false), "3": (20, false),
    "4": (21, false), "6": (22, false), "5": (23, false), "=": (24, false), "9": (25, false),
    "7": (26, false), "-": (27, false), "8": (28, false), "0": (29, false), "]": (30, false),
    "o": (31, false), "u": (32, false), "[": (33, false), "i": (34, false), "p": (35, false),
    "l": (37, false), "j": (38, false), "'": (39, false), "k": (40, false), ";": (41, false),
    "\\": (42, false), ",": (43, false), "/": (44, false), "n": (45, false), "m": (46, false),
    ".": (47, false), "`": (50, false), " ": (49, false), "\n": (36, false), "\t": (48, false),
    "A": (0, true), "S": (1, true), "D": (2, true), "F": (3, true), "H": (4, true),
    "G": (5, true), "Z": (6, true), "X": (7, true), "C": (8, true), "V": (9, true),
    "B": (11, true), "Q": (12, true), "W": (13, true), "E": (14, true), "R": (15, true),
    "Y": (16, true), "T": (17, true), "!": (18, true), "@": (19, true), "#": (20, true),
    "$": (21, true), "^": (22, true), "%": (23, true), "+": (24, true), "(": (25, true),
    "&": (26, true), "_": (27, true), "*": (28, true), ")": (29, true), "}": (30, true),
    "O": (31, true), "U": (32, true), "{": (33, true), "I": (34, true), "P": (35, true),
    "L": (37, true), "J": (38, true), "\"": (39, true), "K": (40, true), ":": (41, true),
    "|": (42, true), "<": (43, true), "?": (44, true), "N": (45, true), "M": (46, true),
    ">": (47, true), "~": (50, true),
]

let namedKeyMap: [String: KeySpec] = [
    "return": (36, false), "enter": (36, false), "tab": (48, false), "space": (49, false),
    "delete": (51, false), "backspace": (51, false), "escape": (53, false), "esc": (53, false),
    "left": (123, false), "right": (124, false), "down": (125, false), "up": (126, false),
    "home": (115, false), "end": (119, false), "pageup": (116, false), "pagedown": (121, false),
    "f1": (122, false), "f2": (120, false), "f3": (99, false), "f4": (118, false),
    "f5": (96, false), "f6": (97, false), "f7": (98, false), "f8": (100, false),
    "f9": (101, false), "f10": (109, false), "f11": (103, false), "f12": (111, false),
]

let modifierMap: [String: CGKeyCode] = [
    "ctrl": 59, "control": 59, "alt": 58, "option": 58, "shift": 56,
    "cmd": 55, "command": 55, "meta": 55,
]

func resolveKey(_ token: String, caseInsensitiveLetters: Bool = false) -> KeySpec? {
    let lower = token.lowercased()
    if let named = namedKeyMap[lower] { return named }
    if caseInsensitiveLetters && token.count == 1, let ch = token.lowercased().first, let mapped = asciiKeyMap[ch] {
        return (mapped.code, false)
    }
    if token.count == 1, let ch = token.first, let mapped = asciiKeyMap[ch] {
        return mapped
    }
    if let first = token.first, let mapped = asciiKeyMap[first] {
        return mapped
    }
    return nil
}

func tagInjected(_ ev: CGEvent) {
    ev.setIntegerValueField(.eventSourceUserData, value: kInjectedMagic)
}

func postKey(src: CGEventSource, code: CGKeyCode, down: Bool, flags: CGEventFlags = [], targetPid: pid_t?) {
    guard let ev = CGEvent(keyboardEventSource: src, virtualKey: code, keyDown: down) else { return }
    if !flags.isEmpty { ev.flags = flags }
    tagInjected(ev)
    if let pid = targetPid {
        ev.postToPid(pid)
    } else {
        ev.post(tap: .cghidEventTap)
    }
}

func postMouse(src: CGEventSource, type: CGEventType, point: CGPoint, button: CGMouseButton) {
    guard let ev = CGEvent(mouseEventSource: src, mouseType: type, mouseCursorPosition: point, mouseButton: button) else { return }
    tagInjected(ev)
    ev.post(tap: .cghidEventTap)
}

// MARK: - Intercept mode

final class InterceptState {
    var tap: CFMachPort?
    var consumeMouse = true
    var consumeKeyboard = true
    var hotkeyCode: CGKeyCode = 51
    var hotkeyShift = true
}

func runIntercept() -> Never {
    let modeStr = argValue("--mode", in: args) ?? "both"
    guard ["mouse", "keyboard", "both"].contains(modeStr) else {
        emitJSON(["ok": false, "status": "error", "error": "invalid --mode: \(modeStr)"])
        exit(64)
    }
    let consumeMouse = modeStr == "mouse" || modeStr == "both"
    let consumeKeyboard = modeStr == "keyboard" || modeStr == "both"
    let hotkeyCode = CGKeyCode(argValue("--hotkey-code", in: args).flatMap { UInt16($0) } ?? 51)
    let hotkeyShift = (argValue("--hotkey-shift", in: args) ?? "1") != "0"
    let parentPidArg = argValue("--parent-pid", in: args).flatMap { pid_t($0) }
    let maxSeconds = argValue("--max-seconds", in: args).flatMap { Double($0) } ?? 0

    if IsSecureEventInputEnabled() {
        emitJSON(["ok": false, "status": "blocked", "error": "IsSecureEventInputEnabled=true; refusing to intercept"])
        exit(2)
    }
    let listen = CGPreflightListenEventAccess()
    let ax = AXIsProcessTrusted()
    // Active event taps (defaultTap) that suppress events require Accessibility and Input Monitoring permission.
    guard listen && ax else {
        emitJSON([
            "ok": false,
            "status": "permission_required",
            "error": "Accessibility + Input Monitoring TCC permission required for active intercept",
            "accessibility": ax,
            "listen_event_access": listen,
        ])
        exit(2)
    }

    var maskTypes: [CGEventType] = [.tapDisabledByTimeout, .tapDisabledByUserInput]
    if consumeMouse {
        maskTypes += [.mouseMoved, .leftMouseDown, .leftMouseUp, .rightMouseDown, .rightMouseUp,
                      .otherMouseDown, .otherMouseUp, .leftMouseDragged, .rightMouseDragged,
                      .otherMouseDragged, .scrollWheel]
    }
    if consumeKeyboard {
        maskTypes += [.keyDown, .keyUp, .flagsChanged]
    }
    let mask: CGEventMask = maskTypes.reduce(CGEventMask(0)) { acc, t in
        acc | (CGEventMask(1) << CGEventMask(t.rawValue))
    }

    let state = InterceptState()
    state.consumeMouse = consumeMouse
    state.consumeKeyboard = consumeKeyboard
    state.hotkeyCode = hotkeyCode
    state.hotkeyShift = hotkeyShift

    let callback: CGEventTapCallBack = { _, type, event, userInfo in
        guard let userInfo = userInfo else { return Unmanaged.passUnretained(event) }
        let st = Unmanaged<InterceptState>.fromOpaque(userInfo).takeUnretainedValue()
        if type == .tapDisabledByTimeout || type == .tapDisabledByUserInput {
            if let tap = st.tap { CGEvent.tapEnable(tap: tap, enable: true) }
            emitJSON([
                "ok": true,
                "kind": "tap_status",
                "status": "reenabled",
                "reason": type == .tapDisabledByTimeout ? "timeout" : "user_input",
                "ts": Int(Date().timeIntervalSince1970 * 1000),
            ])
            return Unmanaged.passUnretained(event)
        }
        // Events injected by our own adapters carry the magic marker and must pass through untouched.
        let magic = event.getIntegerValueField(.eventSourceUserData)
        if magic == kInjectedMagic { return Unmanaged.passUnretained(event) }
        if IsSecureEventInputEnabled() { return Unmanaged.passUnretained(event) }

        let ts = Int(Date().timeIntervalSince1970 * 1000)
        let srcPid = event.getIntegerValueField(.eventSourceUnixProcessID)
        let base: [String: Any] = ["ok": true, "ts": ts, "source_pid": srcPid]

        switch type {
        case .mouseMoved, .leftMouseDragged, .rightMouseDragged, .otherMouseDragged:
            let p = event.location
            var ev = base
            ev["kind"] = type == .mouseMoved ? "mouse_move" : "mouse_drag"
            ev["x"] = Double(p.x)
            ev["y"] = Double(p.y)
            emitJSON(ev)
            return st.consumeMouse ? nil : Unmanaged.passUnretained(event)
        case .leftMouseDown, .leftMouseUp, .rightMouseDown, .rightMouseUp, .otherMouseDown, .otherMouseUp:
            let p = event.location
            var ev = base
            ev["kind"] = "mouse_click"
            ev["x"] = Double(p.x)
            ev["y"] = Double(p.y)
            let isDown = (type == .leftMouseDown || type == .rightMouseDown || type == .otherMouseDown)
            ev["down"] = isDown
            switch type {
            case .leftMouseDown, .leftMouseUp: ev["button"] = "left"
            case .rightMouseDown, .rightMouseUp: ev["button"] = "right"
            default: ev["button"] = "other"
            }
            emitJSON(ev)
            return st.consumeMouse ? nil : Unmanaged.passUnretained(event)
        case .scrollWheel:
            let p = event.location
            var ev = base
            ev["kind"] = "scroll"
            ev["x"] = Double(p.x)
            ev["y"] = Double(p.y)
            ev["delta_y"] = event.getIntegerValueField(.scrollWheelEventDeltaAxis1)
            ev["delta_x"] = event.getIntegerValueField(.scrollWheelEventDeltaAxis2)
            emitJSON(ev)
            return st.consumeMouse ? nil : Unmanaged.passUnretained(event)
        case .keyDown, .keyUp:
            let code = event.getIntegerValueField(.keyboardEventKeycode)
            let flags = event.flags
            let shiftDown = flags.contains(.maskShift)
            let isHotkey = (code == Int64(st.hotkeyCode) && (!st.hotkeyShift || shiftDown))
            var ev = base
            ev["kind"] = type == .keyDown ? "key_down" : "key_up"
            ev["code"] = code
            ev["flags"] = Int64(bitPattern: UInt64(flags.rawValue))
            ev["shift"] = shiftDown
            emitJSON(ev)
            // Pass the configured exit hotkey through so the Carbon global hotkey
            // (hotkey_daemon) can receive it; all other keys are consumed.
            if isHotkey {
                return Unmanaged.passUnretained(event)
            }
            return st.consumeKeyboard ? nil : Unmanaged.passUnretained(event)
        case .flagsChanged:
            let code = event.getIntegerValueField(.keyboardEventKeycode)
            var ev = base
            ev["kind"] = "flags_changed"
            ev["code"] = code
            ev["flags"] = Int64(bitPattern: UInt64(event.flags.rawValue))
            emitJSON(ev)
            // Modifier-only transitions are forwarded so global hotkeys still work
            // while keyboard interception is active.
            return Unmanaged.passUnretained(event)
        default:
            return Unmanaged.passUnretained(event)
        }
    }

    guard let tap = CGEvent.tapCreate(
        tap: .cgSessionEventTap,
        place: .headInsertEventTap,
        options: .defaultTap,
        eventsOfInterest: mask,
        callback: callback,
        userInfo: Unmanaged.passUnretained(state).toOpaque()
    ) else {
        emitJSON(["ok": false, "status": "permission_required", "error": "CGEvent.tapCreate returned nil (missing Accessibility/Input Monitoring?)"])
        exit(2)
    }
    state.tap = tap

    let source = CFMachPortCreateRunLoopSource(kCFAllocatorDefault, tap, 0)
    CFRunLoopAddSource(CFRunLoopGetCurrent(), source, .commonModes)
    CGEvent.tapEnable(tap: tap, enable: true)

    signal(SIGINT, SIG_IGN)
    signal(SIGTERM, SIG_IGN)
    let stopHandler: () -> Void = {
        CGEvent.tapEnable(tap: tap, enable: false)
        emitJSON(["ok": true, "kind": "intercept_stop", "ts": Int(Date().timeIntervalSince1970 * 1000)])
        exit(0)
    }
    let sigIntSrc = DispatchSource.makeSignalSource(signal: SIGINT, queue: .main)
    sigIntSrc.setEventHandler(handler: stopHandler)
    sigIntSrc.resume()
    let sigTermSrc = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
    sigTermSrc.setEventHandler(handler: stopHandler)
    sigTermSrc.resume()

    let heartbeatTimer = Timer(timeInterval: 1.0, repeats: true) { _ in
        emitJSON(["ok": true, "kind": "heartbeat", "ts": Int(Date().timeIntervalSince1970 * 1000)])
    }
    RunLoop.current.add(heartbeatTimer, forMode: .common)

    let parentPid = parentPidArg ?? getppid()
    let watchdogTimer = Timer(timeInterval: 0.5, repeats: true) { _ in
        if getppid() != parentPid {
            CGEvent.tapEnable(tap: tap, enable: false)
            emitJSON(["ok": true, "kind": "intercept_stop", "reason": "parent_exit", "ts": Int(Date().timeIntervalSince1970 * 1000)])
            exit(0)
        }
    }
    RunLoop.current.add(watchdogTimer, forMode: .common)

    if maxSeconds > 0 {
        let deadlineTimer = Timer(timeInterval: maxSeconds, repeats: false) { _ in
            CGEvent.tapEnable(tap: tap, enable: false)
            emitJSON(["ok": true, "kind": "intercept_stop", "reason": "max_seconds", "ts": Int(Date().timeIntervalSince1970 * 1000)])
            exit(0)
        }
        RunLoop.current.add(deadlineTimer, forMode: .common)
    }

    emitJSON([
        "ok": true,
        "status": "ok",
        "action": "intercept",
        "mode": modeStr,
        "hotkey_code": Int(hotkeyCode),
        "hotkey_shift": hotkeyShift,
    ])
    CFRunLoopRun()
    exit(0)
}

let args = CommandLine.arguments
let mode = args.count > 1 ? args[1] : "--probe"

if mode == "--intercept" {
    runIntercept()
}

if mode == "--probe" {
    let ax = AXIsProcessTrusted()
    let listen = CGPreflightListenEventAccess()
    let post = CGPreflightPostEventAccess()
    let secure = IsSecureEventInputEnabled()
    let status: String
    if secure {
        status = "blocked"
    } else if ax && listen && post {
        status = "available"
    } else {
        status = "permission_required"
    }
    emitJSON([
        "ok": true,
        "status": status,
        "accessibility": ax,
        "listen_event_access": listen,
        "post_event_access": post,
        "secure_input_enabled": secure,
    ])
    exit(0)
}

if mode == "--position" {
    let point = CGEvent(source: nil)?.location ?? .zero
    emitJSON(["ok": true, "status": "ok", "x": Double(point.x), "y": Double(point.y)])
    exit(0)
}

if IsSecureEventInputEnabled() {
    emitJSON(["ok": false, "status": "blocked", "error": "IsSecureEventInputEnabled=true; refusing to intercept or inject"])
    exit(2)
}

if !CGPreflightPostEventAccess() && !AXIsProcessTrusted() {
    emitJSON(["ok": false, "status": "permission_required", "error": "PostEvent/Accessibility TCC permission required"])
    exit(2)
}

let targetPid: pid_t? = argValue("--target-pid", in: args).flatMap { pid_t($0) }
if let pid = targetPid, !checkFrontmostSafety(targetPid: pid) {
    emitJSON(["ok": false, "status": "blocked", "error": "frontmostApplication.pid != target_pid(\(pid)); refusing global injection"])
    exit(3)
}

guard let src = CGEventSource(stateID: .hidSystemState) else {
    emitJSON(["ok": false, "status": "error", "error": "CGEventSource creation failed"])
    exit(1)
}

switch mode {
case "--move":
    guard args.count >= 4, let x = Double(args[2]), let y = Double(args[3]) else {
        emitJSON(["ok": false, "status": "error", "error": "usage: --move <x> <y>"])
        exit(64)
    }
    let pt = CGPoint(x: x, y: y)
    CGWarpMouseCursorPosition(pt)
    if let ev = CGEvent(mouseEventSource: src, mouseType: .mouseMoved, mouseCursorPosition: pt, mouseButton: .left) {
        tagInjected(ev)
        ev.post(tap: .cghidEventTap)
    }
    emitJSON(["ok": true, "status": "ok", "action": "move", "x": x, "y": y])

case "--click":
    guard args.count >= 4, let x = Double(args[2]), let y = Double(args[3]) else {
        emitJSON(["ok": false, "status": "error", "error": "usage: --click <x> <y> [--button left|right] [--target-pid <pid>] [--no-restore]"])
        exit(64)
    }
    let rightButton = (argValue("--button", in: args) ?? "left").lowercased() == "right"
    let orig = CGEvent(source: nil)?.location
    let pt = CGPoint(x: x, y: y)
    CGWarpMouseCursorPosition(pt)
    usleep(30_000)
    postMouse(src: src, type: .mouseMoved, point: pt, button: rightButton ? .right : .left)
    usleep(20_000)
    postMouse(src: src, type: rightButton ? .rightMouseDown : .leftMouseDown, point: pt, button: rightButton ? .right : .left)
    usleep(45_000)
    postMouse(src: src, type: rightButton ? .rightMouseUp : .leftMouseUp, point: pt, button: rightButton ? .right : .left)
    if !args.contains("--no-restore"), let o = orig {
        usleep(30_000)
        CGWarpMouseCursorPosition(o)
    }
    emitJSON(["ok": true, "status": "ok", "action": "click", "x": x, "y": y, "button": rightButton ? "right" : "left"])

case "--wheel":
    guard args.count >= 3, let dy = Int(args[2]) else {
        emitJSON(["ok": false, "status": "error", "error": "usage: --wheel <delta_y> [--wheel-x <delta_x>] [--target-pid <pid>]"])
        exit(64)
    }
    let dx = argValue("--wheel-x", in: args).flatMap { Int($0) } ?? 0
    if dy == 0 && dx == 0 {
        emitJSON(["ok": false, "status": "error", "error": "delta_y and delta_x cannot both be zero"])
        exit(64)
    }
    guard let ev = CGEvent(
        scrollWheelEvent2Source: src,
        units: .line,
        wheelCount: 2,
        wheel1: Int32(clamping: dy),
        wheel2: Int32(clamping: dx),
        wheel3: 0
    ) else {
        emitJSON(["ok": false, "status": "error", "error": "CGEvent scroll wheel creation failed"])
        exit(1)
    }
    tagInjected(ev)
    if let pid = targetPid {
        ev.postToPid(pid)
    } else {
        ev.post(tap: .cghidEventTap)
    }
    emitJSON(["ok": true, "status": "ok", "action": "wheel", "delta_y": dy, "delta_x": dx])

case "--type-unicode":
    guard args.count >= 3 else {
        emitJSON(["ok": false, "status": "error", "error": "usage: --type-unicode <text> [--target-pid <pid>]"])
        exit(64)
    }
    let text = args[2]
    for scalar in text.utf16 {
        var ch = scalar
        guard let down = CGEvent(keyboardEventSource: src, virtualKey: 0, keyDown: true),
              let up = CGEvent(keyboardEventSource: src, virtualKey: 0, keyDown: false) else { continue }
        down.keyboardSetUnicodeString(stringLength: 1, unicodeString: &ch)
        up.keyboardSetUnicodeString(stringLength: 1, unicodeString: &ch)
        tagInjected(down)
        tagInjected(up)
        if let pid = targetPid {
            down.postToPid(pid)
            usleep(20_000)
            up.postToPid(pid)
        } else {
            down.post(tap: .cghidEventTap)
            usleep(20_000)
            up.post(tap: .cghidEventTap)
        }
        usleep(25_000)
    }
    emitJSON(["ok": true, "status": "ok", "action": "type_unicode", "length": text.count])

case "--type-ascii":
    guard args.count >= 3 else {
        emitJSON(["ok": false, "status": "error", "error": "usage: --type-ascii <text> [--delay-ms N] [--target-pid <pid>]"])
        exit(64)
    }
    let text = args[2]
    let delayMs = argValue("--delay-ms", in: args).flatMap { Double($0) } ?? 20.0
    var mappings: [KeySpec] = []
    mappings.reserveCapacity(text.count)
    for ch in text {
        guard let mapping = asciiKeyMap[ch] else {
            emitJSON(["ok": false, "status": "error", "error": "unsupported ASCII character for --type-ascii: \(ch)"])
            exit(64)
        }
        mappings.append(mapping)
    }
    for mapping in mappings {
        if mapping.shift {
            postKey(src: src, code: 56, down: true, flags: .maskShift, targetPid: targetPid)
        }
        let flags: CGEventFlags = mapping.shift ? .maskShift : []
        postKey(src: src, code: mapping.code, down: true, flags: flags, targetPid: targetPid)
        usleep(8_000)
        postKey(src: src, code: mapping.code, down: false, flags: flags, targetPid: targetPid)
        if mapping.shift {
            postKey(src: src, code: 56, down: false, flags: [], targetPid: targetPid)
        }
        if delayMs > 0 {
            usleep(useconds_t(max(0, delayMs) * 1000.0))
        }
    }
    emitJSON(["ok": true, "status": "ok", "action": "type_ascii", "length": text.count])

case "--combo":
    guard args.count >= 3 else {
        emitJSON(["ok": false, "status": "error", "error": "usage: --combo <k1,k2,...> [--target-pid <pid>]"])
        exit(64)
    }
    let tokens = args[2].split(separator: ",").map { String($0).trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
    guard let mainToken = tokens.last, let mainKey = resolveKey(mainToken, caseInsensitiveLetters: true) else {
        emitJSON(["ok": false, "status": "error", "error": "cannot resolve combo key in: \(args[2])"])
        exit(64)
    }
    var modCodes: [CGKeyCode] = []
    var flags: CGEventFlags = []
    for token in tokens.dropLast() {
        guard let code = modifierMap[token.lowercased()] else {
            emitJSON(["ok": false, "status": "error", "error": "unknown modifier: \(token)"])
            exit(64)
        }
        modCodes.append(code)
        switch code {
        case 59: flags.insert(.maskControl)
        case 58: flags.insert(.maskAlternate)
        case 56: flags.insert(.maskShift)
        case 55: flags.insert(.maskCommand)
        default: break
        }
    }
    if mainKey.shift { flags.insert(.maskShift) }
    for code in modCodes {
        postKey(src: src, code: code, down: true, flags: flags, targetPid: targetPid)
    }
    if !modCodes.isEmpty { usleep(10_000) }
    postKey(src: src, code: mainKey.code, down: true, flags: flags, targetPid: targetPid)
    usleep(25_000)
    postKey(src: src, code: mainKey.code, down: false, flags: flags, targetPid: targetPid)
    for code in modCodes.reversed() {
        postKey(src: src, code: code, down: false, flags: [], targetPid: targetPid)
    }
    emitJSON(["ok": true, "status": "ok", "action": "combo", "keys": tokens, "key_code": Int(mainKey.code)])

case "--key-code":
    guard args.count >= 3, let code = UInt16(args[2]) else {
        emitJSON(["ok": false, "status": "error", "error": "usage: --key-code <code> [--down|--up] [--target-pid <pid>]"])
        exit(64)
    }
    let sendDown = args.contains("--down") || !args.contains("--up")
    let sendUp = args.contains("--up") || !args.contains("--down")
    if sendDown {
        postKey(src: src, code: code, down: true, targetPid: targetPid)
    }
    if sendDown && sendUp { usleep(35_000) }
    if sendUp {
        postKey(src: src, code: code, down: false, targetPid: targetPid)
    }
    emitJSON(["ok": true, "status": "ok", "action": "key_code", "code": code, "down": sendDown, "up": sendUp])

case "--mouse-path-file":
    guard args.count >= 3 else {
        emitJSON(["ok": false, "status": "error", "error": "usage: --mouse-path-file <json> [--drag] [--target-pid <pid>]"])
        exit(64)
    }
    let isDrag = args.contains("--drag")
    guard let data = FileManager.default.contents(atPath: args[2]),
          let raw = try? JSONSerialization.jsonObject(with: data),
          let rows = raw as? [[NSNumber]] else {
        emitJSON(["ok": false, "status": "error", "error": "invalid mouse path json file: \(args[2])"])
        exit(64)
    }
    let points: [(CGPoint, Double)] = rows.compactMap { row in
        guard row.count >= 3 else { return nil }
        return (CGPoint(x: row[0].doubleValue, y: row[1].doubleValue), row[2].doubleValue)
    }
    guard let first = points.first else {
        emitJSON(["ok": false, "status": "error", "error": "mouse path has no points"])
        exit(64)
    }
    if isDrag {
        CGWarpMouseCursorPosition(first.0)
        usleep(20_000)
        postMouse(src: src, type: .leftMouseDown, point: first.0, button: .left)
        usleep(20_000)
        for (idx, item) in points.enumerated().dropFirst() {
            let (pt, delayMs) = item
            if delayMs > 0 { usleep(useconds_t(delayMs * 1000.0)) }
            CGWarpMouseCursorPosition(pt)
            postMouse(src: src, type: .leftMouseDragged, point: pt, button: .left)
            _ = idx
        }
        if let last = points.last {
            usleep(20_000)
            postMouse(src: src, type: .leftMouseUp, point: last.0, button: .left)
        }
    } else {
        for (idx, item) in points.enumerated() {
            let (pt, delayMs) = item
            if idx > 0 && delayMs > 0 { usleep(useconds_t(delayMs * 1000.0)) }
            CGWarpMouseCursorPosition(pt)
            postMouse(src: src, type: .mouseMoved, point: pt, button: .left)
        }
    }
    emitJSON([
        "ok": true,
        "status": "ok",
        "action": isDrag ? "drag" : "move_path",
        "points": points.count,
    ])

default:
    emitJSON(["ok": false, "status": "error", "error": "unknown mode: \(mode)"])
    exit(64)
}
