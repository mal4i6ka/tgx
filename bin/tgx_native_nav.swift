// Telegram macOS: resolve a navigation label to the nearest actionable ancestor.
import AppKit
import ApplicationServices

func attr(_ node: AXUIElement, _ key: String) -> CFTypeRef? {
    var value: CFTypeRef?
    return AXUIElementCopyAttributeValue(node, key as CFString, &value) == .success ? value : nil
}
func pressable(_ node: AXUIElement) -> Bool {
    var actions: CFArray?
    return AXUIElementCopyActionNames(node, &actions) == .success && (actions as? [String] ?? []).contains("AXPress")
}
func fail(_ message: String) -> Never {
    FileHandle.standardError.write(Data((message + "\n").utf8)); exit(1)
}
let args = Array(CommandLine.arguments.dropFirst())
guard args.count == 3, ["help", "back"].contains(args[1]), ["probe", "press"].contains(args[2]) else { fail("expected window, help|back, probe|press") }
guard AXIsProcessTrusted() else { fail("нет разрешения macOS Accessibility") }
let apps = NSRunningApplication.runningApplications(withBundleIdentifier: "ru.keepcoder.Telegram")
let windows = apps.flatMap { attr(AXUIElementCreateApplication($0.processIdentifier), "AXWindows") as? [AXUIElement] ?? [] }.filter {
    (attr($0, "AXTitle") as? String)?.caseInsensitiveCompare(args[0]) == .orderedSame
}
guard windows.count == 1 else { fail("число окон с таким точным заголовком: \(windows.count); действий нет") }
let labels: Set<String> = args[1] == "help" ? ["help", "help center", "support", "помощь", "поддержка", "центр помощи"] : ["back", "назад"]
var stack: [(AXUIElement, Bool, AXUIElement?)] = [(windows[0], false, nil)]
var hits: [AXUIElement] = []
while let (node, inside, parent) = stack.popLast() {
    let role = attr(node, "AXRole") as? String ?? ""
    if ["AXTextField", "AXTextArea", "AXSecureTextField"].contains(role) { continue }
    let web = inside || role == "AXWebArea"
    let target = web && role != "AXWebArea" ? (pressable(node) ? node : parent) : nil
    if let target = target {
        let keys = role == "AXStaticText" ? ["AXValue", "AXTitle", "AXDescription"] : ["AXTitle", "AXDescription"]
        if keys.contains(where: { labels.contains((attr(node, $0) as? String ?? "").trimmingCharacters(in: .whitespacesAndNewlines).lowercased()) }),
           !hits.contains(where: { CFEqual($0,target) }) { hits.append(target) }
    }
    for child in attr(node, "AXChildren") as? [AXUIElement] ?? [] { stack.append((child,web,target)) }
}
var pressed = false
if args[2] == "press" {
    guard hits.count == 1 else { fail("совпадений: \(hits.count); нажатия не было") }
    guard AXUIElementPerformAction(hits[0], "AXPress" as CFString) == .success else { fail("Telegram не принял AXPress") }
    pressed = true
}
let result: [String: Any] = ["action": args[1], "matches": hits.count, "press_dispatched": pressed]
print(String(decoding: try JSONSerialization.data(withJSONObject: result), as: UTF8.self))
