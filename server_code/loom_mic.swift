import AVFoundation
import Foundation

// macOS 原生系统级回声消除录音守护进程（AVAudioEngine + VoiceProcessingIO）
// 硬件级消除整个 Mac 扬声器外放的音乐/B站视频/游戏声，只输出 16kHz Int16 单声道人声 PCM 到 stdout。

func emitErr(_ obj: [String: Any]) {
    if let data = try? JSONSerialization.data(withJSONObject: obj),
       let s = String(data: data, encoding: .utf8) {
        fputs(s + "\n", stderr)
        fflush(stderr)
    }
}

let semaphore = DispatchSemaphore(value: 0)
var micGranted = false
switch AVCaptureDevice.authorizationStatus(for: .audio) {
case .authorized:
    micGranted = true
case .notDetermined:
    AVCaptureDevice.requestAccess(for: .audio) { ok in
        micGranted = ok
        semaphore.signal()
    }
    _ = semaphore.wait(timeout: .now() + 15)
default:
    micGranted = false
}

if !micGranted {
    emitErr(["ok": false, "error": "mic_permission_denied"])
    exit(2)
}

let engine = AVAudioEngine()
let input = engine.inputNode

var vpEnabled = false
if CommandLine.arguments.contains("--aec") {
do {
    try input.setVoiceProcessingEnabled(true)
    vpEnabled = true
    input.isVoiceProcessingBypassed = false
    input.isVoiceProcessingAGCEnabled = true
    if #available(macOS 14.0, *) {
        // 保持外放音乐音量不被压低（最小 ducking），同时依靠系统硬件 AEC 将外放声从麦克风相减消除
        input.voiceProcessingOtherAudioDuckingConfiguration = AVAudioVoiceProcessingOtherAudioDuckingConfiguration(
            enableAdvancedDucking: false,
            duckingLevel: .min
        )
    }
} catch {
    emitErr(["ok": false, "warn": "voice_processing_fallback: \(error.localizedDescription)"])
}

}

let inFmt = input.outputFormat(forBus: 0)
guard inFmt.sampleRate > 0, inFmt.channelCount > 0,
      let outFmt = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 16000, channels: 1, interleaved: true),
      let converter = AVAudioConverter(from: inFmt, to: outFmt) else {
    emitErr(["ok": false, "error": "audio_format_init_failed"])
    exit(3)
}

let stdoutHandle = FileHandle.standardOutput
let outRatio = 16000.0 / inFmt.sampleRate
var pcmAccum = Data()
let chunkBytes = 640  // 20ms @ 16kHz 16-bit mono

input.installTap(onBus: 0, bufferSize: 1024, format: inFmt) { buffer, _ in
    let outFrames = AVAudioFrameCount(max(64, Int(ceil(Double(buffer.frameLength) * outRatio)) + 16))
    guard let outBuf = AVAudioPCMBuffer(pcmFormat: outFmt, frameCapacity: outFrames) else { return }

    var consumed = false
    var err: NSError?
    let status = converter.convert(to: outBuf, error: &err) { _, outStatus in
        if consumed {
            outStatus.pointee = .noDataNow
            return nil
        }
        consumed = true
        outStatus.pointee = .haveData
        return buffer
    }

    if (status == .haveData || status == .inputRanDry), outBuf.frameLength > 0, let ch = outBuf.int16ChannelData {
        pcmAccum.append(UnsafeRawBufferPointer(start: ch[0], count: Int(outBuf.frameLength) * 2).bindMemory(to: UInt8.self))
        if pcmAccum.count >= chunkBytes {
            stdoutHandle.write(pcmAccum)
            pcmAccum.removeAll(keepingCapacity: true)
        }
    }
}

do {
    engine.prepare()
    try engine.start()
    emitErr([
        "ok": true,
        "voice_processing": vpEnabled,
        "in_rate": Int(inFmt.sampleRate),
        "in_ch": Int(inFmt.channelCount),
        "out_rate": 16000,
    ])
} catch {
    emitErr(["ok": false, "error": "engine_start_failed: \(error.localizedDescription)"])
    exit(4)
}

// 监听 stdin QUIT / EOF 自动安全退出
DispatchQueue.global(qos: .background).async {
    while let line = readLine() {
        if line.trimmingCharacters(in: .whitespacesAndNewlines) == "QUIT" {
            engine.stop()
            exit(0)
        }
    }
    engine.stop()
    exit(0)
}

RunLoop.main.run()
