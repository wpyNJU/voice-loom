import AppKit
import CoreGraphics
import Foundation
import QuartzCore

// 屏幕顶部常驻悬浮「AI 正在操控电脑」状态条 + 独立 AI 虚拟光标 + 屏幕接管对话卡片 + 点击波纹 + 物理 ESC 急停
// 所有悬浮窗均设置 sharingType = .none（对你完全可见，对 AI 截屏 100% 隐身）

final class HudController: NSObject {
    var panel: NSPanel!
    var label: NSTextField!
    var stopBtn: NSButton!

    // 独立 AI 虚拟光标窗口（紫色发光箭头 + AI 标签，不抢占用户物理鼠标）
    var aiCursorPanel: NSPanel!

    // 模型请求接管 / 屏幕说话卡片（不退出会话，等待用户处理后点「继续执行」）
    var askPanel: NSPanel?
    var askTextLabel: NSTextField?

    // 屏幕上常驻堆叠消息流（用户说的话 + AI 退出/状态说明，新句子依次放到新的位置，绝不自动收起）
    var feedPanels: [NSPanel] = []
    var feedItems: [(role: String, text: String)] = []

    var globalMonitor: Any?
    var localMonitor: Any?
    var exiting = false

    func start(initialText: String) {
        let screen = NSScreen.main ?? NSScreen.screens.first!
        let sf = screen.visibleFrame
        let width: CGFloat = 580
        let height: CGFloat = 40
        let x = sf.midX - width / 2.0
        let y = sf.maxY - height - 10

        panel = NSPanel(
            contentRect: NSRect(x: x, y: y, width: width, height: height),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        panel.level = .statusBar
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = true
        panel.hidesOnDeactivate = false
        panel.sharingType = .none
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary]

        let root = NSView(frame: NSRect(x: 0, y: 0, width: width, height: height))
        root.wantsLayer = true
        root.layer?.cornerRadius = 20
        root.layer?.backgroundColor = NSColor(calibratedRed: 0.11, green: 0.06, blue: 0.08, alpha: 0.94).cgColor
        root.layer?.borderWidth = 1.5
        root.layer?.borderColor = NSColor(calibratedRed: 0.94, green: 0.27, blue: 0.27, alpha: 0.95).cgColor

        let dot = NSView(frame: NSRect(x: 14, y: 14, width: 12, height: 12))
        dot.wantsLayer = true
        dot.layer?.cornerRadius = 6
        dot.layer?.backgroundColor = NSColor(calibratedRed: 1.0, green: 0.28, blue: 0.28, alpha: 1.0).cgColor
        root.addSubview(dot)

        label = NSTextField(labelWithString: initialText)
        label.frame = NSRect(x: 34, y: 10, width: width - 156, height: 20)
        label.textColor = NSColor(calibratedWhite: 0.98, alpha: 1.0)
        label.font = NSFont.systemFont(ofSize: 13, weight: .semibold)
        label.lineBreakMode = .byTruncatingTail
        root.addSubview(label)

        stopBtn = NSButton(frame: NSRect(x: width - 114, y: 6, width: 102, height: 28))
        stopBtn.title = "ESC 退出控制"
        stopBtn.isBordered = false
        stopBtn.wantsLayer = true
        stopBtn.layer?.cornerRadius = 14
        stopBtn.layer?.backgroundColor = NSColor(calibratedRed: 0.88, green: 0.20, blue: 0.20, alpha: 1.0).cgColor
        stopBtn.contentTintColor = .white
        stopBtn.font = NSFont.systemFont(ofSize: 12, weight: .bold)
        stopBtn.target = self
        stopBtn.action = #selector(onStopClicked)
        root.addSubview(stopBtn)

        panel.contentView = root
        panel.orderFrontRegardless()

        setupAICursor()

        // 全局 + 本地监听物理 ESC 键（keyCode 53），忽略 AI 自己通过 loom-cu 合成的 ESC（userData == 0x4C4F4F4D）
        globalMonitor = NSEvent.addGlobalMonitorForEvents(matching: .keyDown) { [weak self] ev in
            if ev.keyCode == 53 {
                let tag = ev.cgEvent?.getIntegerValueField(.eventSourceUserData) ?? 0
                if tag != 0x4C4F4F4D {
                    self?.triggerStop(reason: "esc")
                }
            }
        }
        localMonitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { [weak self] ev in
            if ev.keyCode == 53 {
                let tag = ev.cgEvent?.getIntegerValueField(.eventSourceUserData) ?? 0
                if tag != 0x4C4F4F4D {
                    self?.triggerStop(reason: "esc")
                    return nil
                }
            }
            return ev
        }

        // 后台线程读取 stdin 更新文本、AI 光标位置、点击动画、接管卡片或退出
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            while let line = readLine() {
                let s = line.trimmingCharacters(in: .whitespacesAndNewlines)
                if s == "QUIT" {
                    DispatchQueue.main.async { NSApp.terminate(nil) }
                    return
                }
                if s.hasPrefix("CURSOR:") {
                    let parts = s.split(separator: ":")
                    if parts.count >= 3, let nx = Double(parts[1]), let ny = Double(parts[2]) {
                        DispatchQueue.main.async {
                            self?.moveAICursor(normX: nx, normY: ny)
                        }
                    }
                    continue
                }
                if s.hasPrefix("CLICK:") {
                    let parts = s.split(separator: ":")
                    if parts.count >= 3, let nx = Double(parts[1]), let ny = Double(parts[2]) {
                        let act = parts.count >= 4 ? String(parts[3]) : "click"
                        DispatchQueue.main.async {
                            self?.moveAICursor(normX: nx, normY: ny)
                            self?.showClickRipple(normX: nx, normY: ny, action: act)
                        }
                    }
                    continue
                }
                if s.hasPrefix("ASK:") {
                    let msg = String(s.dropFirst(4)).replacingOccurrences(of: "\\n", with: "\n")
                    DispatchQueue.main.async {
                        self?.showAskCard(message: msg)
                    }
                    continue
                }
                if s == "CLEAR_ASK" {
                    DispatchQueue.main.async {
                        self?.hideAskCard()
                    }
                    continue
                }
                if s.hasPrefix("SUB:") {
                    let msg = String(s.dropFirst(4))
                    DispatchQueue.main.async {
                        self?.showSubtitle(text: msg)
                    }
                    continue
                }
                if s.hasPrefix("SAY:") {
                    let msg = String(s.dropFirst(4)).replacingOccurrences(of: "\\n", with: "\n")
                    DispatchQueue.main.async {
                        self?.showAISay(text: msg)
                    }
                    continue
                }
                if !s.isEmpty {
                    DispatchQueue.main.async {
                        self?.label.stringValue = s
                    }
                }
            }
            DispatchQueue.main.async { NSApp.terminate(nil) }
        }
    }

    // MARK: - 独立 AI 虚拟光标

    func setupAICursor() {
        let w: CGFloat = 68
        let h: CGFloat = 34
        let p = NSPanel(
            contentRect: NSRect(x: -200, y: -200, width: w, height: h),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        p.level = .screenSaver
        p.isOpaque = false
        p.backgroundColor = .clear
        p.hasShadow = true
        p.sharingType = .none
        p.ignoresMouseEvents = true
        p.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .transient]

        let v = NSView(frame: NSRect(x: 0, y: 0, width: w, height: h))
        v.wantsLayer = true

        // 指针尖端在左上角 (2, h-2)
        let arrow = CAShapeLayer()
        let path = CGMutablePath()
        path.move(to: CGPoint(x: 2, y: h - 2))
        path.addLine(to: CGPoint(x: 2, y: h - 22))
        path.addLine(to: CGPoint(x: 8, y: h - 16))
        path.addLine(to: CGPoint(x: 15, y: h - 18))
        path.closeSubpath()
        arrow.path = path
        arrow.fillColor = NSColor(calibratedRed: 0.55, green: 0.36, blue: 0.98, alpha: 0.98).cgColor
        arrow.strokeColor = NSColor.white.cgColor
        arrow.lineWidth = 1.8
        v.layer?.addSublayer(arrow)

        // 右下角 "AI" 胶囊标签
        let pill = NSTextField(labelWithString: "AI")
        pill.frame = NSRect(x: 16, y: 4, width: 28, height: 18)
        pill.alignment = .center
        pill.wantsLayer = true
        pill.layer?.cornerRadius = 9
        pill.layer?.backgroundColor = NSColor(calibratedRed: 0.48, green: 0.23, blue: 0.93, alpha: 0.95).cgColor
        pill.layer?.borderWidth = 1.0
        pill.layer?.borderColor = NSColor.white.withAlphaComponent(0.85).cgColor
        pill.textColor = .white
        pill.font = NSFont.systemFont(ofSize: 10, weight: .bold)
        v.addSubview(pill)

        p.contentView = v
        aiCursorPanel = p
    }

    func moveAICursor(normX: Double, normY: Double) {
        let bounds = CGDisplayBounds(CGMainDisplayID())
        let cx = max(0.0, min(1000.0, normX))
        let cy = max(0.0, min(1000.0, normY))
        let px = bounds.origin.x + (cx / 1000.0) * bounds.size.width
        let py = bounds.origin.y + (cy / 1000.0) * bounds.size.height
        let appKitY = bounds.size.height - py

        // 指针尖端在 (2, h-2)，让尖端精准对准目标点 (px, appKitY)
        let targetOrigin = NSPoint(x: px - 2, y: appKitY - (aiCursorPanel.frame.height - 2))
        if !aiCursorPanel.isVisible {
            aiCursorPanel.setFrameOrigin(targetOrigin)
            aiCursorPanel.orderFrontRegardless()
        } else {
            NSAnimationContext.runAnimationGroup { ctx in
                ctx.duration = 0.14
                ctx.timingFunction = CAMediaTimingFunction(name: .easeOut)
                aiCursorPanel.animator().setFrameOrigin(targetOrigin)
            }
        }
    }

    // MARK: - 屏幕接管对话卡片（不退出会话）

    func showAskCard(message: String) {
        hideAskCard()
        let screen = NSScreen.main ?? NSScreen.screens.first!
        let sf = screen.visibleFrame
        let width: CGFloat = 560
        let height: CGFloat = 136
        let x = sf.midX - width / 2.0
        let y = sf.maxY - 56 - height

        let p = NSPanel(
            contentRect: NSRect(x: x, y: y, width: width, height: height),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        p.level = .statusBar
        p.isOpaque = false
        p.backgroundColor = .clear
        p.hasShadow = true
        p.hidesOnDeactivate = false
        p.sharingType = .none
        p.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary]

        let root = NSView(frame: NSRect(x: 0, y: 0, width: width, height: height))
        root.wantsLayer = true
        root.layer?.cornerRadius = 16
        root.layer?.backgroundColor = NSColor(calibratedRed: 0.10, green: 0.08, blue: 0.18, alpha: 0.96).cgColor
        root.layer?.borderWidth = 1.6
        root.layer?.borderColor = NSColor(calibratedRed: 0.96, green: 0.65, blue: 0.14, alpha: 0.95).cgColor

        let title = NSTextField(labelWithString: "⏸️ AI 暂停等待你接管（会话保持中，处理完点「继续执行」或直接语音说）")
        title.frame = NSRect(x: 16, y: height - 30, width: width - 32, height: 18)
        title.textColor = NSColor(calibratedRed: 0.99, green: 0.83, blue: 0.30, alpha: 1.0)
        title.font = NSFont.systemFont(ofSize: 12, weight: .bold)
        root.addSubview(title)

        let body = NSTextField(wrappingLabelWithString: message)
        body.frame = NSRect(x: 16, y: 46, width: width - 32, height: 56)
        body.textColor = NSColor(calibratedWhite: 0.97, alpha: 1.0)
        body.font = NSFont.systemFont(ofSize: 13.5, weight: .medium)
        body.maximumNumberOfLines = 3
        body.lineBreakMode = .byTruncatingTail
        root.addSubview(body)
        askTextLabel = body

        let resumeBtn = NSButton(frame: NSRect(x: width - 266, y: 10, width: 146, height: 30))
        resumeBtn.title = "▶ 我处理好了，继续"
        resumeBtn.isBordered = false
        resumeBtn.wantsLayer = true
        resumeBtn.layer?.cornerRadius = 15
        resumeBtn.layer?.backgroundColor = NSColor(calibratedRed: 0.13, green: 0.72, blue: 0.38, alpha: 1.0).cgColor
        resumeBtn.contentTintColor = .white
        resumeBtn.font = NSFont.systemFont(ofSize: 12, weight: .bold)
        resumeBtn.target = self
        resumeBtn.action = #selector(onResumeClicked)
        root.addSubview(resumeBtn)

        let endBtn = NSButton(frame: NSRect(x: width - 110, y: 10, width: 94, height: 30))
        endBtn.title = "⏹ 结束任务"
        endBtn.isBordered = false
        endBtn.wantsLayer = true
        endBtn.layer?.cornerRadius = 15
        endBtn.layer?.backgroundColor = NSColor(calibratedRed: 0.35, green: 0.18, blue: 0.22, alpha: 1.0).cgColor
        endBtn.contentTintColor = .white
        endBtn.font = NSFont.systemFont(ofSize: 12, weight: .semibold)
        endBtn.target = self
        endBtn.action = #selector(onStopClicked)
        root.addSubview(endBtn)

        p.contentView = root
        p.orderFrontRegardless()
        askPanel = p
    }

    func hideAskCard() {
        askPanel?.orderOut(nil)
        askPanel = nil
        askTextLabel = nil
    }

    func showSubtitle(text: String) {
        let clean = text.trimmingCharacters(in: .whitespacesAndNewlines)
        if clean.isEmpty { return }
        appendFeed(role: "user", text: clean)
    }

    func showAISay(text: String) {
        let clean = text.trimmingCharacters(in: .whitespacesAndNewlines)
        if clean.isEmpty { return }
        appendFeed(role: "ai", text: clean)
    }

    func appendFeed(role: String, text: String) {
        // 避免完全相同的内容重复堆叠
        if let last = feedItems.last, last.role == role && last.text == text {
            return
        }
        feedItems.append((role: role, text: text))
        if feedItems.count > 5 {
            feedItems.removeFirst(feedItems.count - 5)
        }
        renderFeed()
    }

    func renderFeed() {
        for p in feedPanels {
            p.orderOut(nil)
        }
        feedPanels.removeAll()

        let screen = NSScreen.main ?? NSScreen.screens.first!
        let sf = screen.visibleFrame
        let width: CGFloat = 420
        let x = sf.maxX - width - 16
        var topCursor: CGFloat = sf.maxY - 58

        for item in feedItems {
            let isUser = (item.role == "user")
            let isWarn = !isUser && (item.text.hasPrefix("⚠️") || item.text.hasPrefix("⏹️"))
            let prefix = isUser ? "🎙️ 你说" : "🤖 AI 说明"
            let charCount = item.text.count
            let lines = max(1, min(4, Int(ceil(Double(charCount) / 26.0))))
            let cardH: CGFloat = CGFloat(34 + lines * 18)
            let y = topCursor - cardH
            if y < sf.minY + 40 { break }

            let p = NSPanel(
                contentRect: NSRect(x: x, y: y, width: width, height: cardH),
                styleMask: [.borderless, .nonactivatingPanel],
                backing: .buffered,
                defer: false
            )
            p.level = .statusBar
            p.isOpaque = false
            p.backgroundColor = .clear
            p.hasShadow = true
            p.hidesOnDeactivate = false
            p.sharingType = .none
            p.ignoresMouseEvents = true
            p.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary]

            let root = NSView(frame: NSRect(x: 0, y: 0, width: width, height: cardH))
            root.wantsLayer = true
            root.layer?.cornerRadius = 12
            root.layer?.backgroundColor = (isUser
                ? NSColor(calibratedRed: 0.07, green: 0.14, blue: 0.24, alpha: 0.94)
                : NSColor(calibratedRed: 0.08, green: 0.11, blue: 0.18, alpha: 0.96)
            ).cgColor
            root.layer?.borderWidth = 1.3
            root.layer?.borderColor = (isUser
                ? NSColor(calibratedRed: 0.23, green: 0.51, blue: 0.96, alpha: 0.90)
                : (isWarn
                    ? NSColor(calibratedRed: 0.96, green: 0.62, blue: 0.04, alpha: 0.92)
                    : NSColor(calibratedRed: 0.13, green: 0.77, blue: 0.37, alpha: 0.92))
            ).cgColor

            let title = NSTextField(labelWithString: prefix)
            title.frame = NSRect(x: 14, y: cardH - 22, width: width - 28, height: 16)
            title.textColor = isUser
                ? NSColor(calibratedRed: 0.58, green: 0.77, blue: 0.99, alpha: 1.0)
                : (isWarn
                    ? NSColor(calibratedRed: 0.99, green: 0.85, blue: 0.45, alpha: 1.0)
                    : NSColor(calibratedRed: 0.53, green: 0.94, blue: 0.67, alpha: 1.0))
            title.font = NSFont.systemFont(ofSize: 11, weight: .bold)
            root.addSubview(title)

            let lbl = NSTextField(wrappingLabelWithString: item.text)
            lbl.frame = NSRect(x: 14, y: 8, width: width - 28, height: cardH - 32)
            lbl.textColor = NSColor(calibratedWhite: 0.98, alpha: 1.0)
            lbl.font = NSFont.systemFont(ofSize: 13, weight: .medium)
            lbl.maximumNumberOfLines = 4
            lbl.lineBreakMode = .byTruncatingTail
            root.addSubview(lbl)

            p.contentView = root
            p.orderFrontRegardless()
            feedPanels.append(p)
            topCursor = y - 8
        }
    }

    // MARK: - 点击扩散波纹动画

    func showClickRipple(normX: Double, normY: Double, action: String) {
        let bounds = CGDisplayBounds(CGMainDisplayID())
        let cx = max(0.0, min(1000.0, normX))
        let cy = max(0.0, min(1000.0, normY))
        let px = bounds.origin.x + (cx / 1000.0) * bounds.size.width
        let py = bounds.origin.y + (cy / 1000.0) * bounds.size.height
        let appKitY = bounds.size.height - py

        let size: CGFloat = 84
        let ripplePanel = NSPanel(
            contentRect: NSRect(x: px - size / 2.0, y: appKitY - size / 2.0, width: size, height: size),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        ripplePanel.level = .screenSaver
        ripplePanel.isOpaque = false
        ripplePanel.backgroundColor = .clear
        ripplePanel.hasShadow = false
        ripplePanel.sharingType = .none
        ripplePanel.ignoresMouseEvents = true
        ripplePanel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .transient]

        let view = NSView(frame: NSRect(x: 0, y: 0, width: size, height: size))
        view.wantsLayer = true

        let color: NSColor
        if action == "double_click" {
            color = NSColor(calibratedRed: 0.98, green: 0.65, blue: 0.15, alpha: 1.0)
        } else if action == "right_click" {
            color = NSColor(calibratedRed: 0.68, green: 0.36, blue: 0.98, alpha: 1.0)
        } else {
            color = NSColor(calibratedRed: 0.60, green: 0.35, blue: 1.0, alpha: 1.0)
        }

        let ring = CAShapeLayer()
        let ringSize: CGFloat = 44
        ring.frame = CGRect(x: (size - ringSize) / 2, y: (size - ringSize) / 2, width: ringSize, height: ringSize)
        ring.path = CGPath(ellipseIn: CGRect(x: 0, y: 0, width: ringSize, height: ringSize), transform: nil)
        ring.fillColor = color.withAlphaComponent(0.22).cgColor
        ring.strokeColor = color.cgColor
        ring.lineWidth = 3.0
        view.layer?.addSublayer(ring)

        let dot = CAShapeLayer()
        let dotSize: CGFloat = 12
        dot.frame = CGRect(x: (size - dotSize) / 2, y: (size - dotSize) / 2, width: dotSize, height: dotSize)
        dot.path = CGPath(ellipseIn: CGRect(x: 0, y: 0, width: dotSize, height: dotSize), transform: nil)
        dot.fillColor = color.cgColor
        dot.strokeColor = NSColor.white.cgColor
        dot.lineWidth = 2.0
        view.layer?.addSublayer(dot)

        ripplePanel.contentView = view
        ripplePanel.orderFrontRegardless()

        let scaleAnim = CABasicAnimation(keyPath: "transform.scale")
        scaleAnim.fromValue = 0.35
        scaleAnim.toValue = 1.75
        scaleAnim.duration = 0.42
        scaleAnim.timingFunction = CAMediaTimingFunction(name: .easeOut)
        scaleAnim.fillMode = .forwards
        scaleAnim.isRemovedOnCompletion = false

        let fadeAnim = CABasicAnimation(keyPath: "opacity")
        fadeAnim.fromValue = 1.0
        fadeAnim.toValue = 0.0
        fadeAnim.duration = 0.42
        fadeAnim.timingFunction = CAMediaTimingFunction(name: .easeOut)
        fadeAnim.fillMode = .forwards
        fadeAnim.isRemovedOnCompletion = false

        ring.add(scaleAnim, forKey: "scale")
        ring.add(fadeAnim, forKey: "fade")
        dot.add(fadeAnim, forKey: "dotFade")

        DispatchQueue.main.asyncAfter(deadline: .now() + 0.46) {
            ripplePanel.orderOut(nil)
        }
    }

    @objc func onResumeClicked() {
        let tag = NSApp.currentEvent?.cgEvent?.getIntegerValueField(.eventSourceUserData) ?? 0
        if tag == 0x4C4F4F4D { return }
        hideAskCard()
        print("RESUME")
        fflush(stdout)
    }

    @objc func onStopClicked() {
        let tag = NSApp.currentEvent?.cgEvent?.getIntegerValueField(.eventSourceUserData) ?? 0
        if tag == 0x4C4F4F4D { return }
        triggerStop(reason: "button")
    }

    func triggerStop(reason: String) {
        if exiting { return }
        exiting = true
        print("STOP:\(reason)")
        fflush(stdout)
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.05) {
            NSApp.terminate(nil)
        }
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let initial = CommandLine.arguments.count >= 2 ? CommandLine.arguments[1] : "AI 正在操控电脑 · 按 ESC 立即退出控制"
let controller = HudController()
controller.start(initialText: initial)
app.run()
