// vscreen_machine_code.swift — Production Apple machine fingerprint collector & verifier
// Strictly separates --init-baseline <path> (first-time enrollment) from --verify <path> (daily check).
// Raw serial / UUID / MAC values are NEVER printed or stored.
// Compile:
//   swiftc -O vscreen_machine_code.swift -o vscreen_machine_code -framework IOKit -framework CryptoKit -framework Foundation

import Foundation
import IOKit
import CryptoKit
import Darwin

let kSalt = "vscreen-machine-code-v1"
let maxAllowedChanges = 1

func ioPlatformProperty(_ key: String) -> String? {
    let service = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching("IOPlatformExpertDevice"))
    guard service != 0 else { return nil }
    defer { IOObjectRelease(service) }
    guard let prop = IORegistryEntryCreateCFProperty(service, key as CFString, kCFAllocatorDefault, 0) else { return nil }
    let value = prop.takeRetainedValue()
    if let s = value as? String {
        let t = s.trimmingCharacters(in: .whitespacesAndNewlines)
        return t.isEmpty ? nil : t
    }
    if let d = value as? Data, let s = String(data: d, encoding: .utf8) {
        let t = s.trimmingCharacters(in: .whitespacesAndNewlines)
        return t.isEmpty ? nil : t
    }
    return nil
}

func sysctlString(_ name: String) -> String? {
    var size = 0
    guard sysctlbyname(name, nil, &size, nil, 0) == 0, size > 0 else { return nil }
    var buf = [CChar](repeating: 0, count: size)
    guard sysctlbyname(name, &buf, &size, nil, 0) == 0 else { return nil }
    let s = String(cString: buf).trimmingCharacters(in: .whitespacesAndNewlines)
    return s.isEmpty ? nil : s
}

func diskVolumeInfo() -> (uuid: String?, volumeName: String?) {
    let p = Process()
    p.executableURL = URL(fileURLWithPath: "/usr/sbin/diskutil")
    p.arguments = ["info", "-plist", "/"]
    let outPipe = Pipe(), errPipe = Pipe()
    p.standardOutput = outPipe
    p.standardError = errPipe
    do { try p.run() } catch { return (nil, nil) }
    let data = outPipe.fileHandleForReading.readDataToEndOfFile()
    p.waitUntilExit()
    guard let plist = try? PropertyListSerialization.propertyList(from: data, options: [], format: nil) as? [String: Any] else {
        return (nil, nil)
    }
    let uuid = (plist["VolumeUUID"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
    let name = plist["VolumeName"] as? String
    return ((uuid?.isEmpty ?? true) ? nil : uuid, name)
}

func physicalMACs() -> [(name: String, mac: String)] {
    var ifaddr: UnsafeMutablePointer<ifaddrs>?
    guard getifaddrs(&ifaddr) == 0, let first = ifaddr else { return [] }
    defer { freeifaddrs(ifaddr) }
    let excludedPrefixes = ["lo", "utun", "awdl", "llw", "bridge", "anpi", "ap", "gif", "stf", "p2p", "vmenet", "vmnet", "feth"]
    var result: [(String, String)] = []
    var ptr: UnsafeMutablePointer<ifaddrs>? = first
    while let p = ptr {
        let ifa = p.pointee
        defer { ptr = ifa.ifa_next }
        guard let addr = ifa.ifa_addr, addr.pointee.sa_family == UInt8(AF_LINK) else { continue }
        let name = String(cString: ifa.ifa_name)
        if excludedPrefixes.contains(where: { name.hasPrefix($0) }) { continue }
        let sdl = UnsafeRawPointer(addr).assumingMemoryBound(to: sockaddr_dl.self)
        let alen = Int(sdl.pointee.sdl_alen)
        let nlen = Int(sdl.pointee.sdl_nlen)
        guard alen == 6 else { continue }
        var bytes: [UInt8] = []
        withUnsafeBytes(of: sdl.pointee.sdl_data) { raw in
            guard let base = raw.bindMemory(to: UInt8.self).baseAddress, nlen + 6 <= raw.count else { return }
            bytes = (0..<6).map { base[nlen + $0] }
        }
        guard bytes.count == 6, bytes.contains(where: { $0 != 0 }) else { continue }
        let mac = bytes.map { String(format: "%02x", $0) }.joined(separator: ":")
        if !result.contains(where: { $0.1 == mac }) {
            result.append((name, mac))
        }
    }
    return result.sorted { $0.0 < $1.0 }
}

func digest(_ name: String, _ value: String) -> String {
    SHA256.hash(data: Data("\(kSalt)|\(name)|\(value)".utf8)).map { String(format: "%02x", $0) }.joined()
}

func combinedFingerprint(_ hashes: [String: String]) -> String {
    let canonical = hashes.keys.sorted().map { "\($0)=\(hashes[$0]!)" }.joined(separator: "\n")
    return SHA256.hash(data: Data(canonical.utf8)).map { String(format: "%02x", $0) }.joined()
}

struct Baseline: Codable {
    var version: Int
    var algorithm: String
    var createdAt: String
    var componentHashes: [String: String]
    var fingerprint: String
    var meta: [String: String]
}

func emitJSON<T: Encodable>(_ obj: T) {
    let enc = JSONEncoder()
    enc.outputFormatting = [.sortedKeys]
    if let data = try? enc.encode(obj), let s = String(data: data, encoding: .utf8) {
        print(s)
        fflush(stdout)
    }
}

func collectBaseline() -> Baseline {
    let serial = ioPlatformProperty("IOPlatformSerialNumber") ?? ""
    let uuid = ioPlatformProperty("IOPlatformUUID") ?? ""
    let model = sysctlString("hw.model") ?? ""
    let cpu = sysctlString("machdep.cpu.brand_string") ?? ""
    let disk = diskVolumeInfo()
    let macs = physicalMACs()
    let macValue = macs.map { "\($0.name)=\($0.mac)" }.joined(separator: ",")
    let raw: [String: String] = [
        "serial": serial,
        "platform_uuid": uuid,
        "hw_model": model,
        "cpu_brand": cpu,
        "disk_volume_uuid": disk.uuid ?? "",
        "macs": macValue,
    ]
    var hashes: [String: String] = [:]
    for (k, v) in raw { hashes[k] = digest(k, v) }
    return Baseline(
        version: 1,
        algorithm: "sha256(\(kSalt)|component|value); combined=sha256(sorted name=hash)",
        createdAt: ISO8601DateFormatter().string(from: Date()),
        componentHashes: hashes,
        fingerprint: combinedFingerprint(hashes),
        meta: [
            "hw_model": model,
            "cpu_brand": cpu,
            "disk_volume_name": disk.volumeName ?? "?",
            "physical_interfaces": macs.map { $0.name }.joined(separator: ","),
            "max_allowed_component_changes": "\(maxAllowedChanges)",
        ]
    )
}

let args = CommandLine.arguments
let mode = args.count > 1 ? args[1] : "--json"
let current = collectBaseline()

switch mode {
case "--json":
    emitJSON(current)

case "--init-baseline":
    guard args.count >= 3 else {
        fputs("usage: vscreen_machine_code --init-baseline <path>\n", stderr)
        exit(64)
    }
    let path = args[2]
    let enc = JSONEncoder()
    enc.outputFormatting = [.prettyPrinted, .sortedKeys]
    guard let data = try? enc.encode(current) else { exit(1) }
    try? data.write(to: URL(fileURLWithPath: path), options: .atomic)
    emitJSON(["ok": "true", "path": path, "fingerprint": current.fingerprint])

case "--verify":
    guard args.count >= 3 else {
        fputs("usage: vscreen_machine_code --verify <path>\n", stderr)
        exit(64)
    }
    let path = args[2]
    guard let data = try? Data(contentsOf: URL(fileURLWithPath: path)),
          let base = try? JSONDecoder().decode(Baseline.self, from: data) else {
        fputs("error: failed to load baseline at \(path)\n", stderr)
        exit(2)
    }
    let keys = Set(current.componentHashes.keys).union(base.componentHashes.keys).sorted()
    let changed = keys.filter { current.componentHashes[$0] != base.componentHashes[$0] }
    let allowed = changed.count <= maxAllowedChanges
    let payload: [String: String] = [
        "allowed": allowed ? "true" : "false",
        "changed_count": "\(changed.count)",
        "changed": changed.joined(separator: ","),
        "total": "\(keys.count)",
    ]
    emitJSON(payload)
    exit(allowed ? 0 : 1)

default:
    fputs("usage: vscreen_machine_code [--json | --init-baseline <path> | --verify <path>]\n", stderr)
    exit(64)
}
