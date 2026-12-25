// AuthCore.swift — 共享认证/锁定逻辑（测试用；PIN 固定为需求指定的 0000，仅存迭代哈希）
import Foundation
import CryptoKit

struct AuthConfig: Codable {
    let saltHex: String
    let hashHex: String
    let iterations: Int
    let failLimit: Int
    let lockSeconds: Double
    let hotkey: String
    let passwordLength: Int
}

enum AuthCore {
    static var authFilePath: String {
        if let p = ProcessInfo.processInfo.environment["VS_AUTH_FILE"], !p.isEmpty { return p }
        let arg = CommandLine.arguments[0]
        let exePath = arg.hasPrefix("/") ? arg : FileManager.default.currentDirectoryPath + "/" + arg
        let dir = (exePath as NSString).deletingLastPathComponent
        return (dir as NSString).appendingPathComponent("auth.json")
    }

    static func newSaltHex() -> String {
        var rng = SystemRandomNumberGenerator()
        return (0..<16).map { _ in String(format: "%02x", UInt8.random(in: 0...255, using: &rng)) }.joined()
    }

    static func hashPin(_ pin: String, saltHex: String, iterations: Int) -> String {
        var data = Data(saltHex.utf8)
        data.append(Data(pin.utf8))
        var digest = Data(SHA256.hash(data: data))
        if iterations > 1 {
            for _ in 1..<iterations {
                digest = Data(SHA256.hash(data: digest))
            }
        }
        return digest.map { String(format: "%02x", $0) }.joined()
    }

    static func loadConfig() -> AuthConfig? {
        guard let data = try? Data(contentsOf: URL(fileURLWithPath: authFilePath)) else { return nil }
        return try? JSONDecoder().decode(AuthConfig.self, from: data)
    }

    static func isValidPinFormat(_ pin: String) -> Bool {
        let scalars = Array(pin.unicodeScalars)
        guard scalars.count == 4 else { return false }
        return scalars.allSatisfy { $0.value >= 48 && $0.value <= 57 }
    }

    static func constantTimeEquals(_ a: String, _ b: String) -> Bool {
        let ab = Array(a.utf8), bb = Array(b.utf8)
        if ab.count != bb.count { return false }
        var diff: UInt8 = 0
        for i in 0..<ab.count { diff |= ab[i] ^ bb[i] }
        return diff == 0
    }

    static func verifyPin(_ pin: String) -> Bool {
        guard let cfg = loadConfig(), isValidPinFormat(pin) else { return false }
        let h = hashPin(pin, saltHex: cfg.saltHex, iterations: cfg.iterations)
        return constantTimeEquals(h, cfg.hashHex)
    }
}

final class FailureTracker {
    let failLimit: Int
    let lockSeconds: Double
    private(set) var failures: Int = 0
    private(set) var lockedUntil: Date?

    init(limit: Int, lockSeconds: Double) {
        self.failLimit = limit
        self.lockSeconds = lockSeconds
    }

    func isLocked(now: Date = Date()) -> Bool {
        if let until = lockedUntil {
            if now < until { return true }
            lockedUntil = nil
            failures = 0
            return false
        }
        return false
    }

    func remainingLockSeconds(now: Date = Date()) -> Double {
        guard let until = lockedUntil, now < until else { return 0 }
        return until.timeIntervalSince(now)
    }

    /// 返回本次失败后是否触发锁定
    @discardableResult
    func recordFailure(now: Date = Date()) -> Bool {
        failures += 1
        if failures >= failLimit {
            lockedUntil = now.addingTimeInterval(lockSeconds)
            return true
        }
        return false
    }

    func reset() {
        failures = 0
        lockedUntil = nil
    }
}
