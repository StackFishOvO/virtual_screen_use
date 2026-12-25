// password_dialog.swift — 独立进程的密码输入对话框（不经过被拦截的输入链）
// 编译: swiftc -O AuthCore.swift password_dialog.swift -o password_dialog -framework AppKit -framework CryptoKit
import Foundation
import AppKit
import CryptoKit
import Darwin

func out(_ s: String) {
    print(s)
    fflush(stdout)
}

final class DialogController: NSObject, NSTextFieldDelegate, NSWindowDelegate {
    var window: NSWindow!
    var field: NSSecureTextField!
    var statusLabel: NSTextField!
    var finished = false
    let autoPin: String?
    let timeout: Double

    init(autoPin: String?, timeout: Double) {
        self.autoPin = autoPin
        self.timeout = timeout
        super.init()
    }

    func buildUI() {
        let app = NSApplication.shared
        app.setActivationPolicy(.regular)
        app.finishLaunching()

        let frame = NSRect(x: 0, y: 0, width: 460, height: 210)
        window = NSWindow(contentRect: frame,
                          styleMask: [.titled, .closable],
                          backing: .buffered, defer: false)
        window.title = "VSCREEN 强制退出验证"
        window.isReleasedWhenClosed = false
        window.level = .floating
        window.delegate = self

        let content = NSView(frame: frame)
        window.contentView = content

        let hint = NSTextField(labelWithString: "强制退出热键：Shift + Delete　|　请输入 4 位密码退出接管模式")
        hint.frame = NSRect(x: 24, y: 160, width: 412, height: 20)
        hint.font = .systemFont(ofSize: 12)
        hint.textColor = .secondaryLabelColor
        content.addSubview(hint)

        field = NSSecureTextField(frame: NSRect(x: 24, y: 114, width: 412, height: 30))
        field.placeholderString = "4 位数字密码"
        field.font = .monospacedDigitSystemFont(ofSize: 18, weight: .regular)
        field.delegate = self
        field.target = self
        field.action = #selector(submit)
        content.addSubview(field)

        statusLabel = NSTextField(labelWithString: "等待输入密码…")
        statusLabel.frame = NSRect(x: 24, y: 84, width: 412, height: 20)
        statusLabel.font = .systemFont(ofSize: 12)
        statusLabel.textColor = .secondaryLabelColor
        content.addSubview(statusLabel)

        let cancelBtn = NSButton(title: "取消", target: self, action: #selector(cancel))
        cancelBtn.frame = NSRect(x: 248, y: 24, width: 88, height: 32)
        cancelBtn.keyEquivalent = "\u{1b}"
        content.addSubview(cancelBtn)

        let okBtn = NSButton(title: "确认退出", target: self, action: #selector(submit))
        okBtn.frame = NSRect(x: 348, y: 24, width: 88, height: 32)
        okBtn.keyEquivalent = "\r"
        content.addSubview(okBtn)

        window.center()
        window.makeKeyAndOrderFront(nil)
        app.activate(ignoringOtherApps: true)
        window.makeFirstResponder(field)
    }

    func controlTextDidChange(_ obj: Notification) {
        // 只允许 4 位数字
        let digits = field.stringValue.filter { $0.isASCII && $0.isNumber }
        let limited = String(digits.prefix(4))
        if field.stringValue != limited {
            field.stringValue = limited
        }
    }

    @objc func submit() {
        guard !finished else { return }
        let pin = field.stringValue
        let formatOk = AuthCore.isValidPinFormat(pin)
        out("DIALOG_SUBMIT length=\(pin.unicodeScalars.count) format_ok=\(formatOk ? "YES" : "NO")")
        if formatOk && AuthCore.verifyPin(pin) {
            finished = true
            statusLabel.stringValue = "验证通过，正在退出接管模式…"
            statusLabel.textColor = .systemGreen
            out("DIALOG_RESULT=OK")
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.15) { exit(0) }
        } else {
            finished = true
            statusLabel.stringValue = "密码错误（保持接管状态）"
            statusLabel.textColor = .systemRed
            out("DIALOG_RESULT=WRONG")
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.25) { exit(2) }
        }
    }

    @objc func cancel() {
        guard !finished else { return }
        finished = true
        out("DIALOG_RESULT=CANCELLED")
        exit(1)
    }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        cancel()
        return false
    }
}

@main
struct PasswordDialogMain {
    static func main() {
        var autoPin: String? = nil
        var timeout: Double = 30.0
        let args = CommandLine.arguments
        var i = 1
        while i < args.count {
            switch args[i] {
            case "--auto-pin":
                if i + 1 < args.count { autoPin = args[i + 1]; i += 1 }
            case "--timeout":
                if i + 1 < args.count, let v = Double(args[i + 1]) { timeout = v; i += 1 }
            default:
                break
            }
            i += 1
        }

        guard AuthCore.loadConfig() != nil else {
            out("DIALOG_ERROR auth.json not found at \(AuthCore.authFilePath)")
            exit(3)
        }

        let controller = DialogController(autoPin: autoPin, timeout: timeout)
        controller.buildUI()
        out("DIALOG_OPENED pid=\(getpid()) auto_mode=\(autoPin != nil ? "YES" : "NO") timeout=\(Int(timeout))s")

        // 超时自动取消（避免测试遗留窗口）
        DispatchQueue.main.asyncAfter(deadline: .now() + timeout) {
            if !controller.finished {
                controller.finished = true
                out("DIALOG_RESULT=TIMEOUT")
                exit(1)
            }
        }

        // 自动化管道测试：模拟用户输入并提交（仅 --auto-pin 显式启用）
        if let pin = autoPin {
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.8) {
                if !controller.finished {
                    controller.field.stringValue = pin
                    controller.submit()
                }
            }
        }

        NSApplication.shared.run()
    }
}
