import AppKit
import ApplicationServices
import CoreGraphics
import Foundation
import ImageIO
import Vision

struct Payload: Decodable {
    let action: String
    let x: Double?
    let y: Double?
    let x2: Double?
    let y2: Double?
    let text: String?
    let keys: String?
    let delta_x: Int32?
    let delta_y: Int32?
    let duration_ms: Int?
    let image_path: String?
    let points: [[Double]]?
}

func emit(_ obj: [String: Any]) -> Never {
    if let data = try? JSONSerialization.data(withJSONObject: obj, options: []),
       let str = String(data: data, encoding: .utf8) {
        print(str)
    } else {
        print("{\"ok\":false,\"error\":\"json_encode_failed\"}")
    }
    exit(0)
}

let keyCodes: [String: CGKeyCode] = [
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9,
    "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17, "1": 18, "2": 19,
    "3": 20, "4": 21, "6": 22, "5": 23, "=": 24, "9": 25, "7": 26, "-": 27, "8": 28,
    "0": 29, "]": 30, "o": 31, "u": 32, "[": 33, "i": 34, "p": 35, "enter": 36, "return": 36,
    "l": 37, "j": 38, "'": 39, "k": 40, ";": 41, "\\": 42, ",": 43, "/": 44, "n": 45,
    "m": 46, ".": 47, "tab": 48, "space": 49, "spacebar": 49, " ": 49, "`": 50, "backspace": 51, "delete": 51,
    "esc": 53, "escape": 53, "f5": 96, "f6": 97, "f7": 98, "f3": 99, "f8": 100,
    "f9": 101, "f11": 103, "f10": 109, "f12": 111, "home": 115, "pageup": 116,
    "forwarddelete": 117, "f4": 118, "end": 119, "f2": 120, "pagedown": 121, "f1": 122,
    "left": 123, "right": 124, "down": 125, "up": 126,
    "arrowleft": 123, "arrowright": 124, "arrowdown": 125, "arrowup": 126,
    "arrow_left": 123, "arrow_right": 124, "arrow_down": 125, "arrow_up": 126,
    "shift": 56, "lshift": 56,
]

func screenPoint(normX: Double, normY: Double) -> (CGPoint, CGRect) {
    let bounds = CGDisplayBounds(CGMainDisplayID())
    let cx = max(0.0, min(1000.0, normX))
    let cy = max(0.0, min(1000.0, normY))
    let px = bounds.origin.x + (cx / 1000.0) * bounds.size.width
    let py = bounds.origin.y + (cy / 1000.0) * bounds.size.height
    return (CGPoint(x: px, y: py), bounds)
}

func normPoint(px: Double, py: Double, bounds: CGRect) -> (Int, Int) {
    let nx = Int(round(max(0.0, min(1000.0, ((px - bounds.origin.x) / max(1.0, bounds.size.width)) * 1000.0))))
    let ny = Int(round(max(0.0, min(1000.0, ((py - bounds.origin.y) / max(1.0, bounds.size.height)) * 1000.0))))
    return (nx, ny)
}

func postMouse(_ type: CGEventType, at point: CGPoint, button: CGMouseButton, clickState: Int64 = 1) {
    guard let ev = CGEvent(mouseEventSource: nil, mouseType: type, mouseCursorPosition: point, mouseButton: button) else { return }
    ev.setIntegerValueField(.mouseEventClickState, value: clickState)
    ev.setIntegerValueField(.eventSourceUserData, value: 0x4C4F4F4D)
    ev.post(tap: .cghidEventTap)
}

let shiftedCharMap: [Character: (CGKeyCode, Bool)] = [
    "a": (0, false), "b": (11, false), "c": (8, false), "d": (2, false), "e": (14, false),
    "f": (3, false), "g": (5, false), "h": (4, false), "i": (34, false), "j": (38, false),
    "k": (40, false), "l": (37, false), "m": (46, false), "n": (45, false), "o": (31, false),
    "p": (35, false), "q": (12, false), "r": (15, false), "s": (1, false), "t": (17, false),
    "u": (32, false), "v": (9, false), "w": (13, false), "x": (7, false), "y": (16, false),
    "z": (6, false),
    "A": (0, true), "B": (11, true), "C": (8, true), "D": (2, true), "E": (14, true),
    "F": (3, true), "G": (5, true), "H": (4, true), "I": (34, true), "J": (38, true),
    "K": (40, true), "L": (37, true), "M": (46, true), "N": (45, true), "O": (31, true),
    "P": (35, true), "Q": (12, true), "R": (15, true), "S": (1, true), "T": (17, true),
    "U": (32, true), "V": (9, true), "W": (13, true), "X": (7, true), "Y": (16, true),
    "Z": (6, true),
    "0": (29, false), "1": (18, false), "2": (19, false), "3": (20, false), "4": (21, false),
    "5": (23, false), "6": (22, false), "7": (26, false), "8": (28, false), "9": (25, false),
    "-": (27, false), "_": (27, true), "=": (24, false), "+": (24, true),
    ".": (47, false), ",": (43, false), "/": (44, false), ":": (41, true), ";": (41, false),
    " ": (49, false), "[": (33, false), "]": (30, false), "'": (39, false), "\"": (39, true),
]

func typeAsciiDirect(_ text: String) -> Bool {
    guard text.count <= 32, !text.contains("\n") else { return false }
    var seq: [(CGKeyCode, Bool)] = []
    for ch in text {
        guard let pair = shiftedCharMap[ch] else { return false }
        seq.append(pair)
    }
    for (code, needShift) in seq {
        if needShift, let sd = CGEvent(keyboardEventSource: nil, virtualKey: 56, keyDown: true) {
            sd.setIntegerValueField(.eventSourceUserData, value: 0x4C4F4F4D)
            sd.post(tap: .cghidEventTap)
            usleep(6000)
        }
        if let down = CGEvent(keyboardEventSource: nil, virtualKey: code, keyDown: true),
           let up = CGEvent(keyboardEventSource: nil, virtualKey: code, keyDown: false) {
            if needShift {
                down.flags = .maskShift
                up.flags = .maskShift
            }
            down.setIntegerValueField(.eventSourceUserData, value: 0x4C4F4F4D)
            up.setIntegerValueField(.eventSourceUserData, value: 0x4C4F4F4D)
            down.post(tap: .cghidEventTap)
            usleep(10000)
            up.post(tap: .cghidEventTap)
        }
        if needShift, let su = CGEvent(keyboardEventSource: nil, virtualKey: 56, keyDown: false) {
            su.setIntegerValueField(.eventSourceUserData, value: 0x4C4F4F4D)
            su.post(tap: .cghidEventTap)
        }
        usleep(12000)
    }
    return true
}

func typeUnicode(_ text: String) {
    // 1. 短 ASCII / 数字（如 Blender 数值框里的 "0.6"、"-1.5" 或短英文词）：直接发硬件键码，不走 Cmd+V，彻底避免 Blender 误触发 v 键！
    if typeAsciiDirect(text) {
        return
    }
    // 2. 中文或多行长代码：使用 NSPasteboard + Cmd+V 按行分段流式粘贴，兼容 VS Code / Cursor / 浏览器与中文。
    let pb = NSPasteboard.general
    let prevString = pb.string(forType: .string)

    var chunks: [String] = []
    if text.contains("\n") {
        let lines = text.components(separatedBy: "\n")
        for (i, line) in lines.enumerated() {
            let piece = (i < lines.count - 1) ? (line + "\n") : line
            if !piece.isEmpty {
                chunks.append(piece)
            }
        }
    } else if text.count > 40 {
        let chars = Array(text)
        var i = 0
        while i < chars.count {
            let end = min(i + 24, chars.count)
            chunks.append(String(chars[i..<end]))
            i = end
        }
    } else {
        chunks = [text]
    }

    let isWinRemote = isWindowsRemoteFrontmost()
    for (idx, chunk) in chunks.enumerated() {
        pb.clearContents()
        pb.setString(chunk, forType: .string)
        // 远程桌面（如 UURemote/ToDesk/向日葵）需要额外等待剪贴板同步到远端 Windows
        usleep(isWinRemote ? 110000 : 25000)
        _ = sendHotkey(isWinRemote ? "ctrl+v" : "cmd+v")
        usleep(idx < chunks.count - 1 ? 65000 : (isWinRemote ? 140000 : 100000))
    }

    if let prev = prevString {
        pb.clearContents()
        pb.setString(prev, forType: .string)
    }
}

func isWindowsRemoteFrontmost() -> Bool {
    guard let front = NSWorkspace.shared.frontmostApplication else { return false }
    let name = (front.localizedName ?? "").lowercased()
    let bid = (front.bundleIdentifier ?? "").lowercased()
    let keywords = ["uuremote", "todesk", "sunlogin", "rustdesk", "parsec", "moonlight", "remotedesktop", "rdc", "windows app", "teamviewer", "anydesk", "vnc", "nomachine"]
    return keywords.contains { name.contains($0) || bid.contains($0) }
}

func sendHotkey(_ spec: String) -> Bool {
    let parts = spec.lowercased().split(separator: "+").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
    guard !parts.isEmpty else { return false }
    let isWinRemote = isWindowsRemoteFrontmost()
    var flags: CGEventFlags = []
    var mainKey: String? = nil
    for p in parts {
        switch p {
        case "cmd", "command", "meta", "super":
            // 在 Windows 远程桌面（UURemote 等）内，Mac 的 Cmd 会映射成 Windows 的 Win 键（导致 Cmd+L 锁屏、Cmd+V 弹剪贴板历史、Cmd+S 弹搜索），自动转为 Ctrl！
            flags.insert(isWinRemote ? .maskControl : .maskCommand)
        case "ctrl", "control":
            flags.insert(.maskControl)
        case "alt", "opt", "option":
            flags.insert(.maskAlternate)
        case "shift":
            if parts.count == 1 {
                mainKey = "shift"
            } else {
                flags.insert(.maskShift)
            }
        default:
            mainKey = p
        }
    }
    if isWinRemote && flags == .maskControl {
        if mainKey == "left" {
            flags = []
            mainKey = "home"
        } else if mainKey == "right" {
            flags = []
            mainKey = "end"
        }
    }
    guard let keyName = mainKey, let code = keyCodes[keyName] else { return false }
    guard let down = CGEvent(keyboardEventSource: nil, virtualKey: code, keyDown: true),
          let up = CGEvent(keyboardEventSource: nil, virtualKey: code, keyDown: false) else { return false }
    // 对 Blender / 游戏等检查真实修饰键状态的软件，先发硬件修饰键 keyDown 再发主键，彻底避免 Cmd+A/Cmd+V 漏成裸 a/v
    var modCodes: [CGKeyCode] = []
    if flags.contains(.maskCommand) { modCodes.append(55) }
    if flags.contains(.maskControl) { modCodes.append(59) }
    if flags.contains(.maskAlternate) { modCodes.append(58) }
    if flags.contains(.maskShift) { modCodes.append(56) }
    for mc in modCodes {
        if let md = CGEvent(keyboardEventSource: nil, virtualKey: mc, keyDown: true) {
            md.setIntegerValueField(.eventSourceUserData, value: 0x4C4F4F4D)
            md.post(tap: .cghidEventTap)
        }
    }
    if !modCodes.isEmpty { usleep(8000) }
    down.flags = flags
    up.flags = flags
    // 标记为 Loom 合成按键，避免 AI 自己按 Esc 关闭菜单时误触发 HUD 的物理 ESC 急停
    down.setIntegerValueField(.eventSourceUserData, value: 0x4C4F4F4D)
    up.setIntegerValueField(.eventSourceUserData, value: 0x4C4F4F4D)
    down.post(tap: .cghidEventTap)
    let holdUs: useconds_t
    if flags.isEmpty && ["up", "arrowup", "arrow_up"].contains(keyName) {
        holdUs = 320000  // 320ms：既不触发系统连击(编辑器仍单步)，又能让马里奥等平台跳跃游戏跳满高度越过水管
    } else if flags.isEmpty && ["down", "left", "right", "arrowdown", "arrowleft", "arrowright"].contains(keyName) {
        holdUs = 140000
    } else {
        holdUs = 12000
    }
    usleep(holdUs)
    up.post(tap: .cghidEventTap)
    if !modCodes.isEmpty { usleep(8000) }
    for mc in modCodes.reversed() {
        if let mu = CGEvent(keyboardEventSource: nil, virtualKey: mc, keyDown: false) {
            mu.setIntegerValueField(.eventSourceUserData, value: 0x4C4F4F4D)
            mu.post(tap: .cghidEventTap)
        }
    }
    return true
}

func setKeysState(_ spec: String, down: Bool) -> Bool {
    let parts = spec.lowercased().split(separator: "+").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
    guard !parts.isEmpty else { return false }
    var codes: [CGKeyCode] = []
    for p in parts {
        if ["arrow", "key"].contains(p) { continue }
        if let code = keyCodes[p] {
            codes.append(code)
        }
    }
    guard !codes.isEmpty else { return false }
    for code in codes {
        if let ev = CGEvent(keyboardEventSource: nil, virtualKey: code, keyDown: down) {
            ev.post(tap: .cghidEventTap)
        }
    }
    return true
}

func releaseAllCommonKeys() {
    let common: [String] = ["up", "down", "left", "right", "w", "a", "s", "d", "space", "shift"]
    for k in common {
        if let code = keyCodes[k], let ev = CGEvent(keyboardEventSource: nil, virtualKey: code, keyDown: false) {
            ev.post(tap: .cghidEventTap)
        }
    }
}

func holdKeys(_ spec: String, durationMs: Int) -> Bool {
    let parts = spec.lowercased().split(separator: "+").map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
    guard !parts.isEmpty else { return false }
    var flags: CGEventFlags = []
    var codes: [CGKeyCode] = []
    for p in parts {
        switch p {
        case "cmd", "command", "meta", "super":
            flags.insert(.maskCommand)
        case "ctrl", "control":
            flags.insert(.maskControl)
        case "alt", "opt", "option":
            flags.insert(.maskAlternate)
        case "shift":
            if parts.count == 1 {
                codes.append(56)
            } else {
                flags.insert(.maskShift)
            }
        default:
            if let code = keyCodes[p] {
                codes.append(code)
            } else {
                return false
            }
        }
    }
    guard !codes.isEmpty else { return false }
    let clampedMs = max(50, min(5000, durationMs))
    for code in codes {
        if let down = CGEvent(keyboardEventSource: nil, virtualKey: code, keyDown: true) {
            down.flags = flags
            down.post(tap: .cghidEventTap)
        }
    }
    usleep(useconds_t(clampedMs) * 1000)
    for code in codes.reversed() {
        if let up = CGEvent(keyboardEventSource: nil, virtualKey: code, keyDown: false) {
            up.flags = flags
            up.post(tap: .cghidEventTap)
        }
    }
    return true
}

// MARK: - Query normalization & scoring (for AX Tree + Apple Vision OCR)

func extractNeedles(_ raw: String) -> [String] {
    var needles: [String] = []
    let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    if trimmed.isEmpty { return [] }

    // 1. Extract quoted labels like 「操控电脑」 / “发送” / "Save"
    let quotePatterns = ["「([^」]{1,40})」", "“([^”]{1,40})”", "\"([^\"]{1,40})\"", "'([^']{1,40})'"]
    for pat in quotePatterns {
        if let rx = try? NSRegularExpression(pattern: pat) {
            let ns = trimmed as NSString
            let matches = rx.matches(in: trimmed, range: NSRange(location: 0, length: ns.length))
            for m in matches where m.numberOfRanges >= 2 {
                let s = ns.substring(with: m.range(at: 1)).trimmingCharacters(in: .whitespacesAndNewlines)
                if !s.isEmpty && !needles.contains(s) { needles.append(s) }
            }
        }
    }

    // 2. Strip common Chinese/English UI filler words to get core text
    var cleaned = trimmed
    let fillers = [
        "当前前台窗口", "当前窗口", "窗口", "顶部", "底部", "左侧", "右侧", "左上角", "右上角", "左下角", "右下角",
        "红色", "黄色", "绿色", "蓝色", "白色", "黑色", "灰色", "圆点", "按钮", "图标", "输入框", "文本框", "菜单", "标签页", "选项",
        "点击", "按下", "那个", "这个", "里的", "中的", "的", "button", "icon", "tab", "menu", "field", "input", "click"
    ]
    for f in fillers {
        cleaned = cleaned.replacingOccurrences(of: f, with: " ", options: .caseInsensitive)
    }
    cleaned = cleaned.replacingOccurrences(of: "[「」“”\"'()（）\\[\\]]", with: " ", options: .regularExpression)
    let compact = cleaned.split(whereSeparator: { $0.isWhitespace }).joined(separator: " ").trimmingCharacters(in: .whitespacesAndNewlines)
    if !compact.isEmpty && !needles.contains(compact) {
        needles.append(compact)
    }
    if !needles.contains(trimmed) {
        needles.append(trimmed)
    }
    return needles
}

func scoreTextMatch(candidate: String, needles: [String]) -> Int {
    let cand = candidate.trimmingCharacters(in: .whitespacesAndNewlines)
    if cand.isEmpty { return 0 }
    let candLow = cand.lowercased()
    var best = 0
    for (idx, n) in needles.enumerated() {
        let nLow = n.lowercased()
        if nLow.isEmpty { continue }
        let priorityBoost = idx == 0 ? 5 : 0
        if candLow == nLow {
            best = max(best, 100 + priorityBoost)
        } else if candLow.contains(nLow) && nLow.count >= 2 {
            // Prefer tighter matches over huge paragraphs containing the needle
            let ratio = Double(nLow.count) / Double(max(1, candLow.count))
            let s = 72 + Int(ratio * 20.0) + priorityBoost
            best = max(best, s)
        } else if nLow.contains(candLow) && candLow.count >= 2 {
            let ratio = Double(candLow.count) / Double(max(1, nLow.count))
            let s = 55 + Int(ratio * 22.0) + priorityBoost
            best = max(best, s)
        }
    }
    return best
}

// MARK: - Tier 1: macOS Native Accessibility Tree (AXUIElement)

func axAttr(_ el: AXUIElement, _ key: String) -> AnyObject? {
    var val: AnyObject?
    let err = AXUIElementCopyAttributeValue(el, key as CFString, &val)
    return err == .success ? val : nil
}

func axString(_ el: AXUIElement, _ key: String) -> String {
    if let s = axAttr(el, key) as? String {
        return s.trimmingCharacters(in: .whitespacesAndNewlines)
    }
    return ""
}

func axFrame(_ el: AXUIElement) -> CGRect? {
    guard let posVal = axAttr(el, kAXPositionAttribute),
          let sizeVal = axAttr(el, kAXSizeAttribute),
          CFGetTypeID(posVal) == AXValueGetTypeID(),
          CFGetTypeID(sizeVal) == AXValueGetTypeID() else { return nil }
    var pt = CGPoint.zero
    var sz = CGSize.zero
    guard AXValueGetValue(posVal as! AXValue, .cgPoint, &pt),
          AXValueGetValue(sizeVal as! AXValue, .cgSize, &sz) else { return nil }
    if sz.width < 4 || sz.height < 4 { return nil }
    return CGRect(origin: pt, size: sz)
}

let interactiveRoles: Set<String> = [
    "AXButton", "AXTextField", "AXTextArea", "AXSearchField", "AXLink",
    "AXMenuItem", "AXMenuBarItem", "AXCheckBox", "AXRadioButton",
    "AXPopUpButton", "AXTabButton", "AXComboBox", "AXCell"
]

func findInAXTree(query: String) -> [String: Any] {
    let t0 = DispatchTime.now().uptimeNanoseconds
    let bounds = CGDisplayBounds(CGMainDisplayID())
    guard let front = NSWorkspace.shared.frontmostApplication else {
        return ["ok": true, "found": false, "method": "ax", "reason": "no_front_app"]
    }
    let appEl = AXUIElementCreateApplication(front.processIdentifier)
    let qLow = query.lowercased()

    // Collect candidate root windows (focused window first)
    var roots: [AXUIElement] = []
    if let fw = axAttr(appEl, kAXFocusedWindowAttribute) {
        roots.append(fw as! AXUIElement)
    }
    if let wins = axAttr(appEl, kAXWindowsAttribute) as? [AXUIElement] {
        for w in wins.prefix(2) {
            if !roots.contains(where: { CFEqual($0, w) }) {
                roots.append(w)
            }
        }
    }

    // Fast path: standard macOS window traffic-light buttons
    if let win = roots.first {
        var specialAttr: String? = nil
        var specialLabel = ""
        if qLow.contains("最小化") || qLow.contains("minimize") {
            specialAttr = kAXMinimizeButtonAttribute
            specialLabel = "最小化按钮"
        } else if (qLow.contains("关闭") || qLow.contains("close")) && (qLow.contains("窗口") || qLow.contains("红") || qLow.contains("左上") || qLow.count <= 6) {
            specialAttr = kAXCloseButtonAttribute
            specialLabel = "关闭按钮"
        } else if qLow.contains("全屏") || qLow.contains("最大化") || qLow.contains("fullscreen") || qLow.contains("zoom") {
            specialAttr = kAXFullScreenButtonAttribute
            specialLabel = "全屏按钮"
        }
        if let attr = specialAttr, let btnObj = axAttr(win, attr) {
            let btn = btnObj as! AXUIElement
            if let fr = axFrame(btn), bounds.intersects(fr) {
                let (nx, ny) = normPoint(px: Double(fr.midX), py: Double(fr.midY), bounds: bounds)
                let ms = Int((DispatchTime.now().uptimeNanoseconds - t0) / 1_000_000)
                return ["ok": true, "found": true, "method": "ax", "x": nx, "y": ny, "label": specialLabel, "score": 110, "ms": ms]
            }
        }
    }

    // Also include menu bar if query mentions 菜单 / 苹果 / apple
    if qLow.contains("菜单") || qLow.contains("苹果") || qLow.contains("apple") {
        if let mb = axAttr(appEl, kAXMenuBarAttribute) {
            roots.append(mb as! AXUIElement)
        }
    }

    let needles = extractNeedles(query)
    if needles.isEmpty {
        return ["ok": true, "found": false, "method": "ax"]
    }

    var bestScore = 0
    var bestRect: CGRect? = nil
    var bestLabel = ""
    var visited = 0
    let maxNodes = 450
    let maxDepth = 12
    var queue: [(AXUIElement, Int)] = roots.map { ($0, 0) }
    var head = 0

    while head < queue.count && visited < maxNodes {
        let (node, depth) = queue[head]
        head += 1
        visited += 1

        let role = axString(node, kAXRoleAttribute)
        if let fr = axFrame(node), bounds.intersects(fr), fr.width < bounds.width * 0.95, fr.height < bounds.height * 0.95 {
            let title = axString(node, kAXTitleAttribute)
            let desc = axString(node, kAXDescriptionAttribute)
            let help = axString(node, kAXHelpAttribute)
            var valStr = ""
            if role == "AXStaticText" || role == "AXButton" || role == "AXTextField" || role == "AXLink" {
                let v = axString(node, kAXValueAttribute)
                if v.count <= 60 { valStr = v }
            }
            for text in [title, desc, valStr, help] where !text.isEmpty {
                var s = scoreTextMatch(candidate: text, needles: needles)
                if s > 0 && interactiveRoles.contains(role) {
                    s += 15
                }
                if s > bestScore {
                    bestScore = s
                    bestRect = fr
                    bestLabel = text
                }
            }
            if bestScore >= 115 { break }
        }

        if depth < maxDepth {
            if let children = axAttr(node, kAXChildrenAttribute) as? [AXUIElement] {
                for c in children.prefix(60) {
                    queue.append((c, depth + 1))
                }
            }
        }
    }

    let ms = Int((DispatchTime.now().uptimeNanoseconds - t0) / 1_000_000)
    if bestScore >= 70, let fr = bestRect {
        let (nx, ny) = normPoint(px: Double(fr.midX), py: Double(fr.midY), bounds: bounds)
        return ["ok": true, "found": true, "method": "ax", "x": nx, "y": ny, "label": bestLabel, "score": bestScore, "ms": ms]
    }
    return ["ok": true, "found": false, "method": "ax", "visited": visited, "ms": ms]
}

// MARK: - Tier 2: Local Apple Vision OCR (VNRecognizeTextRequest)

func findInOCR(imagePath: String, query: String) -> [String: Any] {
    let t0 = DispatchTime.now().uptimeNanoseconds
    let url = URL(fileURLWithPath: imagePath)
    guard let src = CGImageSourceCreateWithURL(url as CFURL, nil),
          let cgImg = CGImageSourceCreateImageAtIndex(src, 0, nil) else {
        return ["ok": true, "found": false, "method": "ocr", "reason": "image_load_failed"]
    }
    let needles = extractNeedles(query)
    if needles.isEmpty {
        return ["ok": true, "found": false, "method": "ocr"]
    }

    var bestScore = 0
    var bestBox = CGRect.zero
    var bestLabel = ""

    let req = VNRecognizeTextRequest { request, _ in
        guard let obs = request.results as? [VNRecognizedTextObservation] else { return }
        for item in obs {
            guard let top = item.topCandidates(1).first else { continue }
            let txt = top.string.trimmingCharacters(in: .whitespacesAndNewlines)
            if txt.isEmpty { continue }
            let s = scoreTextMatch(candidate: txt, needles: needles)
            if s > bestScore {
                bestScore = s
                bestBox = item.boundingBox
                bestLabel = txt
            }
        }
    }
    req.recognitionLevel = .accurate
    req.recognitionLanguages = ["zh-Hans", "en-US"]
    req.usesLanguageCorrection = false

    let handler = VNImageRequestHandler(cgImage: cgImg, options: [:])
    try? handler.perform([req])

    let ms = Int((DispatchTime.now().uptimeNanoseconds - t0) / 1_000_000)
    if bestScore >= 72 {
        // Vision boundingBox origin is bottom-left normalized [0..1]
        let nx = Int(round(max(0.0, min(1000.0, Double(bestBox.midX) * 1000.0))))
        let ny = Int(round(max(0.0, min(1000.0, (1.0 - Double(bestBox.midY)) * 1000.0))))
        return ["ok": true, "found": true, "method": "ocr", "x": nx, "y": ny, "label": bestLabel, "score": bestScore, "ms": ms]
    }
    return ["ok": true, "found": false, "method": "ocr", "ms": ms]
}

// MARK: - Main Entrypoint & Persistent Daemon

func moveCursor(to point: CGPoint) {
    CGWarpMouseCursorPosition(point)
    postMouse(.mouseMoved, at: point, button: .left)
}

func restoreUserCursor(_ saved: CGPoint?) {
    if let pt = saved {
        usleep(12000)
        CGWarpMouseCursorPosition(pt)
    }
}

// Read-only observations. IDs are local to this daemon; never export window titles.
var observedWindows: [(String, AXUIElement)] = []
func observeFocus(_ reference: String?) -> [String: Any] {
    var info: [String: Any] = ["ok": true]
    var currentID = ""
    if let front = NSWorkspace.shared.frontmostApplication {
        info["app"] = front.localizedName ?? ""
        let app = AXUIElementCreateApplication(front.processIdentifier)
        AXUIElementSetMessagingTimeout(app, 0.25)
        if let focus = axAttr(app, kAXFocusedWindowAttribute),
           CFGetTypeID(focus) == AXUIElementGetTypeID() {
            let win = focus as! AXUIElement
            if let entry = observedWindows.first(where: { CFEqual($0.1, win) }) {
                currentID = entry.0
            } else {
                currentID = String(UUID().uuidString.prefix(12))
                observedWindows.append((currentID, win))
                if observedWindows.count > 32 { observedWindows.removeFirst() }
            }
            info["window"] = currentID
        }
    }
    if let ref = reference, let win = observedWindows.first(where: { $0.0 == ref })?.1 {
        AXUIElementSetMessagingTimeout(win, 0.25)
        if let minimized = axAttr(win, kAXMinimizedAttribute) as? Bool {
            info["reference_state"] = minimized ? "已最小化" : (ref == currentID ? "位于前台" : "未最小化，非前台")
        }
    }
    return info
}

func protectedPoint(_ point: CGPoint) -> Bool {
    if point.x <= 44 && point.y <= 40 { return true }
    var hit: AXUIElement?
    let system = AXUIElementCreateSystemWide()
    AXUIElementSetMessagingTimeout(system, 0.15)
    guard AXUIElementCopyElementAtPosition(system, Float(point.x), Float(point.y), &hit) == .success,
          let element = hit else { return false }
    let role = axString(element, kAXRoleAttribute)
    guard role == "AXMenuItem" || role == "AXMenuBarItem" else { return false }
    let title = axString(element, kAXTitleAttribute).lowercased()
    let name = axString(element, kAXIdentifierAttribute).lowercased()
    return ["睡眠", "关机", "重新启动", "注销", "sleep", "shut down", "restart", "log out", "apple", ""].contains(where: { title.hasPrefix($0) }) ||
        ["sleep", "shutdown", "restart", "logout", "applemenu"].contains(where: { name.contains($0) })
}

func handlePayload(_ payload: Payload) -> [String: Any] {
    if payload.action == "find_ocr" {
        guard let imgPath = payload.image_path, !imgPath.isEmpty,
              let q = payload.text, !q.isEmpty else {
            return ["ok": false, "error": "missing_image_or_text"]
        }
        return findInOCR(imagePath: imgPath, query: q)
    }

    if !AXIsProcessTrusted() {
        return ["ok": false, "error": "need_accessibility", "trusted": false]
    }

    if payload.action == "find_ax" {
        guard let q = payload.text, !q.isEmpty else {
            return ["ok": false, "error": "missing_text"]
        }
        return findInAXTree(query: q)
    }

    if ["click", "double_click", "right_click", "drag", "swipe"].contains(payload.action),
       let x = payload.x, let y = payload.y, protectedPoint(screenPoint(normX: x, normY: y).0) {
        return ["ok": false, "error": "protected_system_menu"]
    }
    switch payload.action {
    case "observe_focus":
        return observeFocus(payload.text)
    case "move":
        guard let x = payload.x, let y = payload.y else { return ["ok": false, "error": "missing_xy"] }
        let (pt, _) = screenPoint(normX: x, normY: y)
        return ["ok": true, "action": "move", "px": Int(pt.x), "py": Int(pt.y)]

    case "click":
        guard let x = payload.x, let y = payload.y else { return ["ok": false, "error": "missing_xy"] }
        let saved = CGEvent(source: nil)?.location
        let (pt, _) = screenPoint(normX: x, normY: y)
        moveCursor(to: pt)
        usleep(16000)
        postMouse(.leftMouseDown, at: pt, button: .left, clickState: 1)
        usleep(18000)
        postMouse(.leftMouseUp, at: pt, button: .left, clickState: 1)
        restoreUserCursor(saved)
        return ["ok": true, "action": "click", "px": Int(pt.x), "py": Int(pt.y)]

    case "double_click":
        guard let x = payload.x, let y = payload.y else { return ["ok": false, "error": "missing_xy"] }
        let saved = CGEvent(source: nil)?.location
        let (pt, _) = screenPoint(normX: x, normY: y)
        moveCursor(to: pt)
        usleep(18000)
        postMouse(.leftMouseDown, at: pt, button: .left, clickState: 1)
        usleep(16000)
        postMouse(.leftMouseUp, at: pt, button: .left, clickState: 1)
        usleep(36000)
        postMouse(.leftMouseDown, at: pt, button: .left, clickState: 2)
        usleep(16000)
        postMouse(.leftMouseUp, at: pt, button: .left, clickState: 2)
        restoreUserCursor(saved)
        return ["ok": true, "action": "double_click", "px": Int(pt.x), "py": Int(pt.y)]

    case "right_click":
        guard let x = payload.x, let y = payload.y else { return ["ok": false, "error": "missing_xy"] }
        let saved = CGEvent(source: nil)?.location
        let (pt, _) = screenPoint(normX: x, normY: y)
        moveCursor(to: pt)
        usleep(18000)
        postMouse(.rightMouseDown, at: pt, button: .right, clickState: 1)
        usleep(20000)
        postMouse(.rightMouseUp, at: pt, button: .right, clickState: 1)
        restoreUserCursor(saved)
        return ["ok": true, "action": "right_click", "px": Int(pt.x), "py": Int(pt.y)]

    case "scroll":
        let saved = CGEvent(source: nil)?.location
        let x = payload.x ?? 500.0
        let y = payload.y ?? 500.0
        let dx = payload.delta_x ?? 0
        let dy = payload.delta_y ?? (dx == 0 ? -5 : 0)
        let (pt, _) = screenPoint(normX: x, normY: y)
        moveCursor(to: pt)
        usleep(14000)
        if let ev = CGEvent(scrollWheelEvent2Source: nil, units: .line, wheelCount: 2, wheel1: dy, wheel2: dx, wheel3: 0) {
            ev.post(tap: .cghidEventTap)
        }
        restoreUserCursor(saved)
        return ["ok": true, "action": "scroll", "px": Int(pt.x), "py": Int(pt.y), "delta_x": Int(dx), "delta_y": Int(dy)]

    case "drag", "swipe":
        guard let x1 = payload.x, let y1 = payload.y, let x2 = payload.x2, let y2 = payload.y2 else {
            return ["ok": false, "error": "missing_drag_coords"]
        }
        let saved = CGEvent(source: nil)?.location
        let (p1, _) = screenPoint(normX: x1, normY: y1)
        let (p2, _) = screenPoint(normX: x2, normY: y2)
        let durMs = max(120, min(2000, payload.duration_ms ?? 320))
        let steps = max(8, min(30, durMs / 20))
        moveCursor(to: p1)
        usleep(22000)
        postMouse(.leftMouseDown, at: p1, button: .left, clickState: 1)
        usleep(18000)
        for i in 1...steps {
            let t = Double(i) / Double(steps)
            let cur = CGPoint(x: p1.x + (p2.x - p1.x) * t, y: p1.y + (p2.y - p1.y) * t)
            CGWarpMouseCursorPosition(cur)
            postMouse(.leftMouseDragged, at: cur, button: .left, clickState: 1)
            usleep(useconds_t((durMs * 1000) / steps))
        }
        usleep(16000)
        postMouse(.leftMouseUp, at: p2, button: .left, clickState: 1)
        restoreUserCursor(saved)
        return ["ok": true, "action": "drag", "px": Int(p1.x), "py": Int(p1.y), "px2": Int(p2.x), "py2": Int(p2.y)]

    case "draw_path":
        guard let rawPts = payload.points, rawPts.count >= 2 else {
            return ["ok": false, "error": "missing_points"]
        }
        var screenPts: [CGPoint] = []
        for pair in rawPts where pair.count >= 2 {
            let (sp, _) = screenPoint(normX: pair[0], normY: pair[1])
            screenPts.append(sp)
        }
        guard screenPts.count >= 2 else { return ["ok": false, "error": "invalid_points"] }
        let saved = CGEvent(source: nil)?.location
        let totalMs = max(120, min(2500, payload.duration_ms ?? max(180, screenPts.count * 70)))
        let subStepsPerSeg = 6
        let segCount = screenPts.count - 1
        let sleepUs = useconds_t(max(4000, (totalMs * 1000) / max(1, segCount * subStepsPerSeg)))
        moveCursor(to: screenPts[0])
        usleep(20000)
        postMouse(.leftMouseDown, at: screenPts[0], button: .left, clickState: 1)
        usleep(16000)
        for idx in 0..<segCount {
            let a = screenPts[idx]
            let b = screenPts[idx + 1]
            for s in 1...subStepsPerSeg {
                let t = Double(s) / Double(subStepsPerSeg)
                let cur = CGPoint(x: a.x + (b.x - a.x) * t, y: a.y + (b.y - a.y) * t)
                CGWarpMouseCursorPosition(cur)
                postMouse(.leftMouseDragged, at: cur, button: .left, clickState: 1)
                usleep(sleepUs)
            }
        }
        usleep(16000)
        postMouse(.leftMouseUp, at: screenPts.last!, button: .left, clickState: 1)
        restoreUserCursor(saved)
        return ["ok": true, "action": "draw_path", "points": screenPts.count, "px": Int(screenPts[0].x), "py": Int(screenPts[0].y)]

    case "type":
        guard let text = payload.text, !text.isEmpty else { return ["ok": false, "error": "missing_text"] }
        typeUnicode(text)
        return ["ok": true, "action": "type", "length": text.count]

    case "hotkey":
        guard let keys = payload.keys, !keys.isEmpty else { return ["ok": false, "error": "missing_keys"] }
        let hkParts = Set(keys.lowercased().split(separator: "+").map { $0.trimmingCharacters(in: .whitespaces) })
        let hasCmd = hkParts.contains("cmd") || hkParts.contains("command") || hkParts.contains("meta") || hkParts.contains("super")
        if hasCmd && (hkParts.contains("q") || hkParts.contains("w")) {
            let front = NSWorkspace.shared.frontmostApplication
            let appName = (front?.localizedName ?? "").lowercased()
            let bundleId = (front?.bundleIdentifier ?? "").lowercased()
            if appName.contains("loom") || bundleId.contains("loom") || appName == "electron" {
                return ["ok": false, "error": "blocked_self_quit: 当前前台窗口是 Loom Desktop 自身，禁止对其执行 Cmd+Q/Cmd+W，请先点击目标应用窗口或页面内关闭按钮", "keys": keys]
            }
        }
        if sendHotkey(keys) {
            return ["ok": true, "action": "hotkey", "keys": keys]
        } else {
            return ["ok": false, "error": "unsupported_hotkey", "keys": keys]
        }

    case "key_hold", "hold":
        guard let keys = payload.keys, !keys.isEmpty else { return ["ok": false, "error": "missing_keys"] }
        let ms = max(50, min(5000, payload.duration_ms ?? 600))
        if holdKeys(keys, durationMs: ms) {
            return ["ok": true, "action": "key_hold", "keys": keys, "duration_ms": ms]
        } else {
            return ["ok": false, "error": "unsupported_hotkey", "keys": keys]
        }

    case "key_down":
        guard let keys = payload.keys, !keys.isEmpty else { return ["ok": false, "error": "missing_keys"] }
        if setKeysState(keys, down: true) {
            return ["ok": true, "action": "key_down", "keys": keys]
        } else {
            return ["ok": false, "error": "unsupported_hotkey", "keys": keys]
        }

    case "key_up":
        let keys = (payload.keys ?? "all").trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if keys.isEmpty || keys == "all" {
            releaseAllCommonKeys()
            return ["ok": true, "action": "key_up", "keys": "all"]
        } else if setKeysState(keys, down: false) {
            return ["ok": true, "action": "key_up", "keys": keys]
        } else {
            return ["ok": false, "error": "unsupported_hotkey", "keys": keys]
        }

    default:
        return ["ok": false, "error": "unknown_action"]
    }
}

let args = CommandLine.arguments
if args.count >= 2 && args[1] == "--check" {
    let bounds = CGDisplayBounds(CGMainDisplayID())
    emit([
        "ok": true,
        "trusted": AXIsProcessTrusted(),
        "screen_width": Int(bounds.size.width),
        "screen_height": Int(bounds.size.height),
    ])
}

if args.count >= 2 && args[1] == "--daemon" {
    while let line = readLine() {
        let trimmed = line.trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed.isEmpty { continue }
        if trimmed == "QUIT" { exit(0) }
        autoreleasepool {
            if let data = trimmed.data(using: .utf8),
               let payload = try? JSONDecoder().decode(Payload.self, from: data) {
                let res = handlePayload(payload)
                if let jd = try? JSONSerialization.data(withJSONObject: res, options: []),
                   let s = String(data: jd, encoding: .utf8) {
                    print(s)
                } else {
                    print("{\"ok\":false,\"error\":\"json_encode_failed\"}")
                }
            } else {
                print("{\"ok\":false,\"error\":\"invalid_json_payload\"}")
            }
            fflush(stdout)
        }
    }
    exit(0)
}

let stdinData = FileHandle.standardInput.readDataToEndOfFile()
guard let payload = try? JSONDecoder().decode(Payload.self, from: stdinData) else {
    emit(["ok": false, "error": "invalid_json_payload"])
}
emit(handlePayload(payload))
