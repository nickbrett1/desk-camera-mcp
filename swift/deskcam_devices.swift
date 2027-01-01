// deskcam-devices — enumerate AVFoundation video devices for desk-camera-mcp.
//
// Outputs the camera list (name, uniqueID, in-use flag) as JSON so the server
// can show available/busy/absent status for the overhead camera and the Razer
// Kiyo Pro Ultra. Device discovery opens no capture session and therefore
// needs no TCC camera grant, so this binary can run directly from the server
// process (unlike deskcam-capture, which launchd must start).
//
// Build on the Mac:
//   swiftc -O -o ~/.local/share/desk-camera/bin/deskcam-devices \
//       swift/deskcam_devices.swift
//
// Usage:
//   deskcam-devices --json

import AVFoundation
import Foundation

var json = false
for arg in CommandLine.arguments.dropFirst() {
    if arg == "--json" {
        json = true
    }
}

let deviceTypes: [AVCaptureDevice.DeviceType] = [
    .external, .builtInWideAngleCamera, .continuityCamera, .deskViewCamera,
]
let discovery = AVCaptureDevice.DiscoverySession(
    deviceTypes: deviceTypes, mediaType: .video, position: .unspecified)

var devices: [[String: Any]] = []
for device in discovery.devices {
    let entry: [String: Any] = [
        "name": device.localizedName,
        "uniqueID": device.uniqueID,
        "modelID": device.modelID,
        "manufacturer": device.manufacturer,
        "inUse": device.isInUseByAnotherApplication,
        "connected": device.isConnected,
    ]
    devices.append(entry)
}

if json {
    let data = try JSONSerialization.data(
        withJSONObject: devices, options: [.sortedKeys])
    FileHandle.standardOutput.write(data)
    FileHandle.standardOutput.write("\n".data(using: .utf8)!)
} else {
    for d in devices {
        let name = d["name"] as? String ?? "?"
        let uid = d["uniqueID"] as? String ?? "?"
        let inUse = (d["inUse"] as? Bool ?? false) ? "busy" : "available"
        print("\(name)\t\(uid)\t\(inUse)")
    }
}
