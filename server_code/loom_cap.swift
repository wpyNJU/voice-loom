import AppKit
import CoreGraphics
import CoreImage
import CoreMedia
import Foundation
import ImageIO
import ScreenCaptureKit
import UniformTypeIdentifiers

// 超低延迟 macOS 原生 ScreenCaptureKit (GPU 硬件缩放 + 零磁盘 I/O 内存 JPEG 编码 + 时序帧差过滤)
// 用法：
//   loom-cap --stream --fps 2 --width 960 --quality 0.6
//   loom-cap --once --width 1024 --quality 0.65

@available(macOS 12.3, *)
final class FastCapturer: NSObject, SCStreamOutput, SCStreamDelegate {
    let targetWidth: Int
    let jpegQuality: CGFloat
    let fps: Double
    let once: Bool
    let cropRectNorm: (Double, Double, Double, Double)?
    let diffThreshold: Double
    let ciContext = CIContext(options: [.useSoftwareRenderer: false])
    var stream: SCStream?
    var seq: Int = 0
    var emitted: Bool = false
    var prevThumb: [UInt8] = []
    var lastKeyTime: UInt64 = 0
    var requestedFrame = ""
    let queue = DispatchQueue(label: "loom.cap.frame", qos: .userInteractive)

    init(width: Int, quality: CGFloat, fps: Double, once: Bool, crop: (Double, Double, Double, Double)? = nil, diffThreshold: Double = 0.012) {
        self.targetWidth = width
        self.jpegQuality = quality
        self.fps = fps
        self.once = once
        self.cropRectNorm = crop
        self.diffThreshold = diffThreshold
    }

    func start() async throws {
        let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
        guard let display = content.displays.first(where: { $0.displayID == CGMainDisplayID() }) else {
            fputs("{\"ok\":false,\"error\":\"no_display\"}\n", stderr)
            exit(1)
        }
        let filter = SCContentFilter(display: display, excludingWindows: [])
        let dispW = Double(display.width)
        let dispH = Double(display.height)
        let cfg = SCStreamConfiguration()
        if let (cx1, cy1, cx2, cy2) = cropRectNorm, cx2 > cx1 + 40, cy2 > cy1 + 40 {
            let rx = max(0.0, min(dispW - 2.0, (cx1 / 1000.0) * dispW))
            let ry = max(0.0, min(dispH - 2.0, (cy1 / 1000.0) * dispH))
            let rw = max(64.0, min(dispW - rx, ((cx2 - cx1) / 1000.0) * dispW))
            let rh = max(64.0, min(dispH - ry, ((cy2 - cy1) / 1000.0) * dispH))
            cfg.sourceRect = CGRect(x: rx, y: ry, width: rw, height: rh)
            let aspect = rh / max(1.0, rw)
            let nativeScale = Double(CGDisplayCopyDisplayMode(display.displayID)?.pixelWidth ?? display.width) / dispW
            let scale = once ? min(nativeScale, Double(targetWidth) / max(rw, rh)) : 1
            let outW = (once ? max(2, Int((rw * scale).rounded())) : max(256, min(Int(rw.rounded()), targetWidth))) & ~1
            let outH = max(2, Int((Double(outW) * aspect).rounded()) & ~1)
            cfg.width = outW
            cfg.height = outH
        } else {
            let aspect = dispH / max(1.0, dispW)
            let outW = min(display.width, targetWidth) & ~1
            let outH = max(2, Int((Double(outW) * aspect).rounded()) & ~1)
            cfg.width = outW
            cfg.height = outH
        }
        cfg.pixelFormat = kCVPixelFormatType_32BGRA
        cfg.minimumFrameInterval = CMTime(value: 1, timescale: CMTimeScale(max(1, Int(fps.rounded()))))
        cfg.queueDepth = 2
        cfg.showsCursor = true

        let s = SCStream(filter: filter, configuration: cfg, delegate: self)
        try s.addStreamOutput(self, type: .screen, sampleHandlerQueue: queue)
        self.stream = s
        try await s.startCapture()
    }

    func computeFastDiff(pixelBuffer: CVPixelBuffer) -> Double {
        CVPixelBufferLockBaseAddress(pixelBuffer, .readOnly)
        defer { CVPixelBufferUnlockBaseAddress(pixelBuffer, .readOnly) }
        guard let base = CVPixelBufferGetBaseAddress(pixelBuffer) else { return 1.0 }
        let w = CVPixelBufferGetWidth(pixelBuffer)
        let h = CVPixelBufferGetHeight(pixelBuffer)
        let bpr = CVPixelBufferGetBytesPerRow(pixelBuffer)
        let ptr = base.assumingMemoryBound(to: UInt8.self)

        // 16x16 = 256 点均匀采样亮度，耗时 < 0.05ms
        let grid = 16
        var curr = [UInt8](repeating: 0, count: grid * grid)
        var idx = 0
        for gy in 0..<grid {
            let py = (gy * h) / grid
            let row = py * bpr
            for gx in 0..<grid {
                let px = (gx * w) / grid
                let off = row + px * 4
                // BGRA -> approx luma
                let b = Int(ptr[off])
                let g = Int(ptr[off + 1])
                let r = Int(ptr[off + 2])
                curr[idx] = UInt8((r * 77 + g * 150 + b * 29) >> 8)
                idx += 1
            }
        }
        if prevThumb.count != curr.count {
            prevThumb = curr
            return 1.0
        }
        var changed = 0
        for i in 0..<curr.count {
            if abs(Int(curr[i]) - Int(prevThumb[i])) > 8 {
                changed += 1
            }
        }
        let ratio = Double(changed) / Double(curr.count)
        if ratio >= diffThreshold {
            prevThumb = curr
        }
        return ratio
    }

    func encodeJPEG(pixelBuffer: CVPixelBuffer) -> Data? {
        let ciImg = CIImage(cvPixelBuffer: pixelBuffer)
        let rect = CGRect(x: 0, y: 0, width: CVPixelBufferGetWidth(pixelBuffer), height: CVPixelBufferGetHeight(pixelBuffer))
        guard let cgImg = ciContext.createCGImage(ciImg, from: rect) else { return nil }
        let out = NSMutableData()
        guard let dest = CGImageDestinationCreateWithData(out as CFMutableData, UTType.jpeg.identifier as CFString, 1, nil) else {
            return nil
        }
        let opts: [CFString: Any] = [kCGImageDestinationLossyCompressionQuality: jpegQuality]
        CGImageDestinationAddImage(dest, cgImg, opts as CFDictionary)
        guard CGImageDestinationFinalize(dest) else { return nil }
        return out as Data
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sampleBuffer: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .screen, sampleBuffer.isValid else { return }
        if once && emitted { return }
        guard let pb = CMSampleBufferGetImageBuffer(sampleBuffer) else { return }

        let t0 = DispatchTime.now().uptimeNanoseconds
        let nowNs = t0
        let diff = once ? 1.0 : computeFastDiff(pixelBuffer: pb)
        let isKey = !requestedFrame.isEmpty || once || (lastKeyTime == 0) || ((nowNs - lastKeyTime) >= 6_000_000_000)

        if !isKey && diff < diffThreshold {
            // 静止帧直接跳过，不编码 JPEG，只发轻量级 skip 统计事件
            let obj: [String: Any] = ["type": "skip", "diff": (diff * 1000).rounded() / 1000]
            if let jd = try? JSONSerialization.data(withJSONObject: obj), let s = String(data: jd, encoding: .utf8) {
                print(s)
                fflush(stdout)
            }
            return
        }

        guard let jpeg = encodeJPEG(pixelBuffer: pb) else { return }
        let capMs = Int((DispatchTime.now().uptimeNanoseconds - t0) / 1_000_000)
        seq += 1
        if isKey { lastKeyTime = nowNs }

        let obj: [String: Any] = [
            "type": "frame",
            "requested": requestedFrame,
            "seq": seq,
            "ts_ms": Int(Date().timeIntervalSince1970 * 1000),
            "keyframe": isKey,
            "w": CVPixelBufferGetWidth(pb),
            "h": CVPixelBufferGetHeight(pb),
            "cap_ms": capMs,
            "bytes": jpeg.count,
            "diff": (diff * 1000).rounded() / 1000,
            "data": jpeg.base64EncodedString(),
        ]
        if let jd = try? JSONSerialization.data(withJSONObject: obj), let s = String(data: jd, encoding: .utf8) {
            print(s)
            fflush(stdout)
        }
        requestedFrame = ""
        if once {
            emitted = true
            Task {
                try? await stream.stopCapture()
                exit(0)
            }
        }
    }
}

// 解析命令行参数
var width = 960
var quality: CGFloat = 0.62
var fps = 2.0
var once = false
var cropRect: (Double, Double, Double, Double)? = nil
var diffThreshold = 0.012
let argv = CommandLine.arguments
var i = 1
while i < argv.count {
    switch argv[i] {
    case "--once":
        once = true
    case "--width":
        if i + 1 < argv.count, let v = Int(argv[i + 1]) { width = max(256, min(1920, v)); i += 1 }
    case "--fps":
        if i + 1 < argv.count, let v = Double(argv[i + 1]) { fps = max(0.5, min(20.0, v)); i += 1 }
    case "--quality":
        if i + 1 < argv.count, let v = Double(argv[i + 1]) { quality = CGFloat(max(0.2, min(0.95, v))); i += 1 }
    case "--diff":
        if i + 1 < argv.count, let v = Double(argv[i + 1]) { diffThreshold = max(0.0, min(0.5, v)); i += 1 }
    case "--crop":
        if i + 1 < argv.count {
            let parts = argv[i + 1].split(separator: ",").compactMap { Double($0.trimmingCharacters(in: .whitespaces)) }
            if parts.count == 4 {
                cropRect = (parts[0], parts[1], parts[2], parts[3])
            }
            i += 1
        }
    default:
        break
    }
    i += 1
}

if #available(macOS 12.3, *) {
    let cap = FastCapturer(width: width, quality: quality, fps: fps, once: once, crop: cropRect, diffThreshold: diffThreshold)
    Task {
        do {
            try await cap.start()
        } catch {
            fputs("{\"ok\":false,\"error\":\"\(error.localizedDescription)\"}\n", stderr)
            exit(2)
        }
    }
    // 监听 stdin EOF，父进程退出时自动关闭
    if !once {
        DispatchQueue.global(qos: .background).async {
            while let line = readLine() {
                if line.hasPrefix("FRAME ") {
                    let marker = String(line.dropFirst(6).prefix(32))
                    cap.queue.async { cap.requestedFrame = marker }
                }
                if line.trimmingCharacters(in: .whitespacesAndNewlines) == "QUIT" {
                    exit(0)
                }
            }
            exit(0)
        }
    }
    RunLoop.main.run()
} else {
    fputs("{\"ok\":false,\"error\":\"macos_12_3_required\"}\n", stderr)
    exit(1)
}
