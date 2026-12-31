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
import AppKit
import CoreImage
import Foundation

func fail(_ message: String) -> Never {
    FileHandle.standardError.write((message + "\n").data(using: .utf8)!)
    exit(1)
}

func note(_ message: String) {
    FileHandle.standardError.write((message + "\n").data(using: .utf8)!)
}


// MARK: - live mode
//
//   deskcam-capture live -d "UVC Camera" -o ~/.local/share/desk-camera/live.jpg \
//       -p .live-pause -a .live-paused -s 1280x720 --fps 15 -q 0.55
//
// A persistent capture session that writes the latest JPEG frame atomically to
// -o over and over (for the gallery's MJPEG live view). The desk camera is
// mounted upside down so each frame is oriented 180 degrees here.
//
// The still capture helper and this process cannot hold the camera at once: the
// server writes -p (pause file), this process stops its session and writes the
// current epoch to -a (ack file), and resumes once -p disappears.

final class LiveState {
    let lock = NSLock()
    var paused = false
    var running = false
    // Last time a frame was actually written (or the session was resumed).
    // The watchdog compares this against the stall threshold; a wedged
    // AVCaptureSession stops delivering sample buffers without any error.
    var lastFrameAt = Date()
    var restarts = 0
}

final class LiveDelegate: NSObject, AVCaptureVideoDataOutputSampleBufferDelegate {
    let outURL: URL
    let quality: Double
    let minInterval: TimeInterval
    let state: LiveState
    let context = CIContext(options: [.useSoftwareRenderer: false])
    var lastEmit = Date.distantPast

    init(outURL: URL, quality: Double, fps: Double, state: LiveState) {
        self.outURL = outURL
        self.quality = quality
        self.minInterval = fps > 0 ? 1.0 / fps : 0
        self.state = state
    }

    func captureOutput(
        _ output: AVCaptureOutput, didOutput sampleBuffer: CMSampleBuffer,
        from connection: AVCaptureConnection
    ) {
        state.lock.lock()
        let paused = state.paused
        state.lock.unlock()
        if paused { return }

        let now = Date()
        if now.timeIntervalSince(lastEmit) < minInterval { return }
        lastEmit = now

        guard let pixelBuffer = CMSampleBufferGetImageBuffer(sampleBuffer) else { return }
        let image = CIImage(cvPixelBuffer: pixelBuffer).oriented(.down)
        guard let cgImage = context.createCGImage(image, from: image.extent) else { return }
        let rep = NSBitmapImageRep(cgImage: cgImage)
        guard
            let data = rep.representation(
                using: .jpeg, properties: [.compressionFactor: quality])
        else { return }
        do {
            try data.write(to: outURL, options: .atomic)
            state.lock.lock()
            state.lastFrameAt = now
            state.lock.unlock()
        } catch {
            // transient write failure — next frame overwrites
        }
    }
}

func runLive(_ args: [String]) -> Never {
    var deviceName = "UVC Camera"
    var outPath = FileManager.default.currentDirectoryPath + "/live.jpg"
    var pausePath = ""
    var ackPath = ""
    var maxWidth = 1280
    var maxHeight = 720
    var fps = 15.0
    var quality = 0.55
    // A running (unpaused) session that writes no frame for this long is
    // treated as wedged and restarted. 0 disables the watchdog.
    var stallSeconds = 10.0

    var i = 0
    while i < args.count {
        switch args[i] {
        case "-d":
            i += 1
            if i < args.count { deviceName = args[i] }
        case "-o":
            i += 1
            if i < args.count { outPath = args[i] }
        case "-p":
            i += 1
            if i < args.count { pausePath = args[i] }
        case "-a":
            i += 1
            if i < args.count { ackPath = args[i] }
        case "-s":
            i += 1
            if i < args.count {
                let parts = args[i].lowercased().split(separator: "x")
                if parts.count == 2, let w = Int(parts[0]), let h = Int(parts[1]), w > 0,
                    h > 0
                {
                    maxWidth = w
                    maxHeight = h
                }
            }
        case "--fps":
            i += 1
            if i < args.count, let v = Double(args[i]), v > 0 { fps = v }
        case "-q":
            i += 1
            if i < args.count, let v = Double(args[i]) { quality = v }
        case "--stall-seconds":
            i += 1
            if i < args.count, let v = Double(args[i]), v >= 0 { stallSeconds = v }
        default:
            break
        }
        i += 1
    }

    let deviceTypes: [AVCaptureDevice.DeviceType] = [
        .external, .builtInWideAngleCamera, .continuityCamera, .deskViewCamera,
    ]
    let discovery = AVCaptureDevice.DiscoverySession(
        deviceTypes: deviceTypes, mediaType: .video, position: .unspecified)
    guard let device = discovery.devices.first(where: { $0.localizedName == deviceName })
    else {
        fail("deskcam-capture live: camera not found: \(deviceName)")
    }

    // Largest format up to the requested size that supports the target frame rate.
    func pickFormat(minFps: Double) -> AVCaptureDevice.Format? {
        var best: AVCaptureDevice.Format?
        var bestPixels = 0
        for format in device.formats {
            let dims = CMVideoFormatDescriptionGetDimensions(format.formatDescription)
            let w = Int(dims.width)
            let h = Int(dims.height)
            if w > maxWidth || h > maxHeight { continue }
            if !format.videoSupportedFrameRateRanges.contains(where: {
                $0.maxFrameRate >= minFps
            }) { continue }
            if w * h > bestPixels {
                bestPixels = w * h
                best = format
            }
        }
        return best
    }
    let format = pickFormat(minFps: fps) ?? pickFormat(minFps: 1.0)
    guard let format = format else {
        fail("deskcam-capture live: no usable capture format for \(deviceName)")
    }

    let session = AVCaptureSession()
    session.beginConfiguration()
    do {
        let input = try AVCaptureDeviceInput(device: device)
        guard session.canAddInput(input) else {
            fail("deskcam-capture live: cannot add camera input")
        }
        session.addInput(input)
        let output = AVCaptureVideoDataOutput()
        output.videoSettings = [
            kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA
        ]
        output.alwaysDiscardsLateVideoFrames = true
        guard session.canAddOutput(output) else {
            fail("deskcam-capture live: cannot add video output")
        }
        session.addOutput(output)
        session.commitConfiguration()

        let state = LiveState()
        let outURL = URL(fileURLWithPath: outPath)
        let delegate = LiveDelegate(
            outURL: outURL, quality: quality, fps: fps, state: state)
        let queue = DispatchQueue(label: "deskcam.live.frames")
        output.setSampleBufferDelegate(delegate, queue: queue)

        func applyFormat() throws {
            try device.lockForConfiguration()
            device.activeFormat = format
            if let range = format.videoSupportedFrameRateRanges.max(by: {
                $0.maxFrameRate < $1.maxFrameRate
            }) {
                device.activeVideoMinFrameDuration = range.minFrameDuration
                device.activeVideoMaxFrameDuration = range.minFrameDuration
            }
            device.unlockForConfiguration()
        }

        session.startRunning()
        state.lock.lock()
        state.running = true
        state.lock.unlock()

        do {
            try applyFormat()
        } catch {
            session.stopRunning()
            fail("deskcam-capture live: format error: \(error)")
        }

        let dims = CMVideoFormatDescriptionGetDimensions(format.formatDescription)
        note(
            "deskcam-capture live: \(deviceName) \(dims.width)x\(dims.height) -> \(outPath)"
        )

        // Watch the pause file. Stopping the session releases the device so the
        // still capture helper can take it; removing the file resumes streaming.
        let control = DispatchQueue(label: "deskcam.live.control")
        let timer = DispatchSource.makeTimerSource(queue: control)
        timer.schedule(deadline: .now() + .milliseconds(100), repeating: .milliseconds(100))
        timer.setEventHandler {
            let wantPause = !pausePath.isEmpty && FileManager.default.fileExists(atPath: pausePath)
            state.lock.lock()
            let alreadyPaused = state.paused
            state.lock.unlock()
            if wantPause == alreadyPaused { return }
            if wantPause {
                session.stopRunning()
                note("deskcam-capture live: paused")
                if !ackPath.isEmpty {
                    try? String(Date().timeIntervalSince1970).write(
                        toFile: ackPath, atomically: true, encoding: .utf8)
                }
            } else {
                session.startRunning()
                try? applyFormat()
                note("deskcam-capture live: resumed")
            }
            state.lock.lock()
            state.paused = wantPause
            // Give a resumed (or freshly paused) session a full grace period
            // before the watchdog judges it.
            state.lastFrameAt = Date()
            state.lock.unlock()
        }
        timer.resume()

        // Watchdog: an AVCaptureSession can stop delivering frames without
        // any error (observed after a couple of days: the helper kept logging
        // "resumed" while live.jpg never changed again). If a running,
        // unpaused session writes nothing for stallSeconds, stop and restart
        // the session rather than stay dark forever.
        if stallSeconds > 0 {
            let watchdog = DispatchSource.makeTimerSource(queue: control)
            watchdog.schedule(deadline: .now() + .seconds(1), repeating: .seconds(1))
            watchdog.setEventHandler {
                state.lock.lock()
                let paused = state.paused
                let last = state.lastFrameAt
                let running = state.running
                state.lock.unlock()
                if paused || !running { return }
                let age = Date().timeIntervalSince(last)
                if age < stallSeconds { return }
                state.lock.lock()
                state.restarts += 1
                let n = state.restarts
                state.lock.unlock()
                note(
                    "deskcam-capture live: no frame for \(Int(age))s — restarting session (restart \(n))"
                )
                session.stopRunning()
                session.startRunning()
                do {
                    try applyFormat()
                } catch {
                    note("deskcam-capture live: format error on restart: \(error)")
                }
                state.lock.lock()
                state.lastFrameAt = Date()
                state.lock.unlock()
            }
            watchdog.resume()
            liveTimerSources.append(watchdog)
        }

        // Stop cleanly on SIGTERM/SIGINT so launchd restarts leave no stale device.
        signal(SIGTERM, SIG_IGN)
        signal(SIGINT, SIG_IGN)
        for sig in [SIGTERM, SIGINT] {
            let src = DispatchSource.makeSignalSource(signal: sig, queue: control)
            src.setEventHandler {
                session.stopRunning()
                exit(0)
            }
            src.resume()
            signalSources.append(src)
        }

        dispatchMain()
    } catch {
        fail("deskcam-capture live: setup error: \(error)")
    }
}

var signalSources: [DispatchSourceSignal] = []
var liveTimerSources: [DispatchSourceTimer] = []

if CommandLine.arguments.count > 1 && CommandLine.arguments[1] == "live" {
    runLive(Array(CommandLine.arguments.dropFirst(2)))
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
