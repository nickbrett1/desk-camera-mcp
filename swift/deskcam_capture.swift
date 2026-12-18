// deskcam-capture — a tiny still-capture helper for the desk camera.
//
// Why this exists: `imagesnap` 0.3.1 has no resolution option and always grabs
// the camera's default 1920x1080 format. The UVC desk camera (VendorID_13028
// ProductID_37909) advertises formats up to 3840x2160; this tool selects the
// highest format up to 3840x2160 (or a lower cap via -s WxH) and writes a JPEG.
//
// CLI-compatible with the subset of imagesnap we call:
//   deskcam-capture -d "UVC Camera" -w 1 <dest.jpg>
//   deskcam-capture -d "UVC Camera" -w 1 -s 1920x1080 <dest.jpg>
//
// Build on the Mac (Xcode command line tools):
//   swiftc -O -o ~/.local/share/desk-camera/bin/deskcam-capture swift/deskcam_capture.swift
//
// TCC note: this must be the process launchd starts (via the capture helper
// LaunchAgent's `exec`), and the binary needs a one-time Camera grant (TCC
// keys on the binary path).

import AVFoundation
import Foundation

func fail(_ message: String) -> Never {
    FileHandle.standardError.write((message + "\n").data(using: .utf8)!)
    exit(1)
}

func note(_ message: String) {
    FileHandle.standardError.write((message + "\n").data(using: .utf8)!)
}

var deviceName = "UVC Camera"
var warmup = 1.0
var dest = "snapshot.jpg"
var maxWidth = 3840
var maxHeight = 2160

let args = CommandLine.arguments
var i = 1
while i < args.count {
    switch args[i] {
    case "-d":
        i += 1
        if i < args.count { deviceName = args[i] }
    case "-w":
        i += 1
        if i < args.count { warmup = Double(args[i]) ?? 1.0 }
    case "-s":
        i += 1
        if i < args.count {
            let parts = args[i].lowercased().split(separator: "x")
            if parts.count == 2, let w = Int(parts[0]), let h = Int(parts[1]), w > 0, h > 0
            {
                maxWidth = w
                maxHeight = h
            }
        }
    case "-n", "-t":
        i += 1  // accepted for compatibility, ignored
    default:
        dest = args[i]
    }
    i += 1
}

final class PhotoDelegate: NSObject, AVCapturePhotoCaptureDelegate {
    var completed = false
    var data: Data?
    var error: Error?

    func photoOutput(
        _ output: AVCapturePhotoOutput, didFinishProcessingPhoto photo: AVCapturePhoto,
        error: Error?
    ) {
        if let error = error {
            self.error = error
        } else {
            self.data = photo.fileDataRepresentation()
        }
        completed = true
    }
}

let deviceTypes: [AVCaptureDevice.DeviceType] = [
    .external, .builtInWideAngleCamera, .continuityCamera, .deskViewCamera,
]
let discovery = AVCaptureDevice.DiscoverySession(
    deviceTypes: deviceTypes, mediaType: .video, position: .unspecified)
guard
    let device = discovery.devices.first(where: {
        $0.localizedName == deviceName
    })
else {
    fail("deskcam-capture: camera not found: \(deviceName)")
}

// Pick the largest supported format up to maxWidth x maxHeight that can do >= 10 fps.
var bestFormat: AVCaptureDevice.Format?
var bestPixels = 0
for format in device.formats {
    let dims = CMVideoFormatDescriptionGetDimensions(format.formatDescription)
    let w = Int(dims.width)
    let h = Int(dims.height)
    if w > maxWidth || h > maxHeight { continue }
    if !format.videoSupportedFrameRateRanges.contains(where: { $0.maxFrameRate >= 10.0 })
    { continue }
    if w * h > bestPixels {
        bestPixels = w * h
        bestFormat = format
    }
}
guard let format = bestFormat else {
    fail("deskcam-capture: no usable capture format for \(deviceName)")
}

let session = AVCaptureSession()
session.beginConfiguration()
session.sessionPreset = .photo
do {
    let input = try AVCaptureDeviceInput(device: device)
    guard session.canAddInput(input) else {
        fail("deskcam-capture: cannot add camera input")
    }
    session.addInput(input)
    let output = AVCapturePhotoOutput()
    guard session.canAddOutput(output) else {
        fail("deskcam-capture: cannot add photo output")
    }
    session.addOutput(output)
    session.commitConfiguration()
} catch {
    fail("deskcam-capture: setup error: \(error)")
}

let dims = CMVideoFormatDescriptionGetDimensions(format.formatDescription)
note("deskcam-capture: \(deviceName) \(dims.width)x\(dims.height)")

session.startRunning()

// Switch the device to the chosen format once the session is running. Setting
// activeFormat moves the session to input-priority so .photo preset does not
// override it. Changing format before startRunning stalls photo capture.
do {
    try device.lockForConfiguration()
    device.activeFormat = format
    if let range = format.videoSupportedFrameRateRanges.max(by: {
        $0.maxFrameRate < $1.maxFrameRate
    }) {
        // The device only accepts the exact duration values it advertises.
        device.activeVideoMinFrameDuration = range.minFrameDuration
        device.activeVideoMaxFrameDuration = range.minFrameDuration
    }
    device.unlockForConfiguration()
} catch {
    session.stopRunning()
    fail("deskcam-capture: format error: \(error)")
}

Thread.sleep(forTimeInterval: warmup)

let delegate = PhotoDelegate()
guard let photoOutput = session.outputs.first as? AVCapturePhotoOutput else {
    session.stopRunning()
    fail("deskcam-capture: no photo output")
}
let settings: AVCapturePhotoSettings
if photoOutput.availablePhotoCodecTypes.contains(.jpeg) {
    settings = AVCapturePhotoSettings(format: [AVVideoCodecKey: AVVideoCodecType.jpeg])
} else {
    settings = AVCapturePhotoSettings()
}
settings.flashMode = .off

photoOutput.capturePhoto(with: settings, delegate: delegate)

// Pump the main run loop while waiting — AVCapturePhotoOutput delivers its
// delegate callback on the main run loop, so blocking on a semaphore here
// would never see it (same wait loop imagesnap uses).
let deadline = Date().addingTimeInterval(120)
while !delegate.completed && Date() < deadline {
    RunLoop.current.run(mode: .default, before: Date(timeIntervalSinceNow: 0.1))
}
session.stopRunning()

guard delegate.completed else {
    fail("deskcam-capture: timed out waiting for the photo")
}
if let error = delegate.error {
    fail("deskcam-capture: capture error: \(error)")
}
guard let data = delegate.data else {
    fail("deskcam-capture: no image data")
}
let url = URL(fileURLWithPath: dest)
do {
    try data.write(to: url, options: .atomic)
} catch {
    fail("deskcam-capture: cannot write \(dest): \(error)")
}
