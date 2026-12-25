// make_auth.swift — 生成 auth.json（按需求将测试密码设为 4 位 0000；只存加盐迭代哈希，不存明文）
import Foundation

@main
struct MakeAuthMain {
    static func main() {
        let args = CommandLine.arguments
        let pin = args.count > 1 ? args[1] : "0000"
        guard AuthCore.isValidPinFormat(pin) else {
            print("PIN must be exactly 4 ASCII digits")
            exit(64)
        }
        let iterations = 50000
        let salt = AuthCore.newSaltHex()
        let hash = AuthCore.hashPin(pin, saltHex: salt, iterations: iterations)
        let cfg = AuthConfig(saltHex: salt, hashHex: hash, iterations: iterations,
                             failLimit: 5, lockSeconds: 60, hotkey: "shift+delete", passwordLength: 4)
        let enc = JSONEncoder()
        enc.outputFormatting = [.prettyPrinted, .sortedKeys]
        do {
            let data = try enc.encode(cfg)
            try data.write(to: URL(fileURLWithPath: AuthCore.authFilePath), options: .atomic)
            print("AUTH_FILE=\(AuthCore.authFilePath)")
            print("AUTH_INITIALIZED password_length=4 iterations=\(iterations) fail_limit=5 lock_seconds=60 hotkey=shift+delete (只保存哈希，测试 PIN 为 0000)")
        } catch {
            print("failed to write auth.json: \(error)")
            exit(1)
        }
    }
}
