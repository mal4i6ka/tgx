import AppKit
import ApplicationServices
import Vision
import ImageIO

func fail(_ text: String) -> Never { FileHandle.standardError.write(Data((text + "\n").utf8)); exit(1) }
func attr(_ node: AXUIElement, _ key: String) -> CFTypeRef? {
    var value: CFTypeRef?
    return AXUIElementCopyAttributeValue(node, key as CFString, &value) == .success ? value : nil
}
func rect(_ node: AXUIElement) -> CGRect? {
    guard let p = attr(node,"AXPosition"), let s = attr(node,"AXSize"), CFGetTypeID(p) == AXValueGetTypeID(), CFGetTypeID(s) == AXValueGetTypeID() else {return nil}
    var point = CGPoint.zero, size = CGSize.zero
    guard AXValueGetValue(p as! AXValue,.cgPoint,&point), AXValueGetValue(s as! AXValue,.cgSize,&size) else {return nil}
    return CGRect(origin:point,size:size)
}
func output(_ obj: Any) throws { print(String(decoding: try JSONSerialization.data(withJSONObject:obj),as:UTF8.self)) }
let args = Array(CommandLine.arguments.dropFirst())
guard args.count >= 2, AXIsProcessTrusted() else {fail("Требуется доступ Accessibility и заголовок окна")}
let windows = NSRunningApplication.runningApplications(withBundleIdentifier:"ru.keepcoder.Telegram").flatMap { app in
    (attr(AXUIElementCreateApplication(app.processIdentifier),"AXWindows") as? [AXUIElement] ?? []).filter { (attr($0,"AXTitle") as? String)?.caseInsensitiveCompare(args[0]) == .orderedSame }.map { (app,$0) }
}
guard windows.count == 1, let (app,window) = windows.first, let bounds = rect(window) else {fail("Не найдено ровно одно окно с таким заголовком")}
let geometry = ["width":bounds.width,"height":bounds.height]
if args[1] == "map" {
    var todo = [window], rows = [[String:Any]]()
    while let node = todo.popLast() {
        let role = attr(node,"AXRole") as? String ?? ""
        if ["AXTextField","AXTextArea","AXSecureTextField"].contains(role) {continue}
        var actions: CFArray?
        if AXUIElementCopyActionNames(node,&actions) == .success, (actions as? [String] ?? []).contains("AXPress"), let r = rect(node) {
            let visible = r.intersection(bounds); if !visible.isEmpty { rows.append(["role":role,"x":visible.midX-bounds.minX,"y":visible.midY-bounds.minY,"width":visible.width,"height":visible.height]) }
        }
        todo.append(contentsOf:(attr(node,"AXChildren") as? [AXUIElement] ?? []).reversed())
    }
    try output(["window":geometry,"pressable":rows])
} else if (args[1] == "image" && args.count == 3) || (args[1] == "icons" && args.count == 2) {
    let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly,.excludeDesktopElements],kCGNullWindowID) as? [[String:Any]] ?? []
    let matches = list.filter { item in
        guard item[kCGWindowOwnerPID as String] as? Int32 == app.processIdentifier, let b=item[kCGWindowBounds as String] as? NSDictionary, let r=CGRect(dictionaryRepresentation:b) else{return false};return r.equalTo(bounds)
    }
    guard matches.count==1, let id=matches[0][kCGWindowNumber as String] as? Int else {fail("Не удалось однозначно выбрать изображение окна")}
    let scan = args[1] == "icons"
    let tmp = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    if scan { try FileManager.default.createDirectory(at:tmp,withIntermediateDirectories:false,attributes:[.posixPermissions:0o700]) }
    defer { if scan { try? FileManager.default.removeItem(at:tmp) } }
    let file = scan ? tmp.appendingPathComponent("scan.png") : URL(fileURLWithPath:args[2])
    let capture=Process();capture.executableURL=URL(fileURLWithPath:"/usr/sbin/screencapture");capture.arguments=["-x","-o","-l",String(id),"-t","png",file.path];try capture.run();capture.waitUntilExit();guard capture.terminationStatus==0 else {fail("Снимок окна недоступен")}
    if !scan { try output(["window":geometry,"png":file.path]); exit(0) }
    // Vision boxes have a bottom-left origin. Work in window points, not Retina pixels.
    func points(_ r:CGRect) -> CGRect { CGRect(x:r.minX*bounds.width,y:(1-r.maxY)*bounds.height,width:r.width*bounds.width,height:r.height*bounds.height) }
    let text=VNRecognizeTextRequest(); text.recognitionLevel = .fast; text.usesLanguageCorrection=false
    let contours=VNDetectContoursRequest(); contours.maximumImageDimension=1536
    try VNImageRequestHandler(url:file).perform([text,contours])
    let words=(text.results ?? []).map {points($0.boundingBox)}
    var boxes=[CGRect]()
    if let obs=contours.results?.first {
        for i in 0..<obs.contourCount {
            let r=points(try obs.contour(at:i).normalizedPath.boundingBoxOfPath)
            guard min(r.width,r.height)>=10, max(r.width,r.height)<=64,
                  min(r.width,r.height)/max(r.width,r.height)>=0.48,
                  !words.contains(where:{$0.contains(CGPoint(x:r.midX,y:r.midY))}) else {continue}
            boxes.append(r)
        }
    }
    var kept=[CGRect]()
    for r in boxes.sorted(by:{$0.width*$0.height > $1.width*$1.height}) {
        if !kept.contains(where:{$0.contains(CGPoint(x:r.midX,y:r.midY))}) {kept.append(r)}
    }
    let rows=kept.sorted { ($0.minY,$0.minX)<($1.minY,$1.minX) }.map {r in
        ["x":Int(r.midX.rounded()),"y":Int(r.midY.rounded()),"width":Int(r.width.rounded()),"height":Int(r.height.rounded())]
    }
    try output(["window":geometry,"visual_candidates":rows])
} else if ["point","click"].contains(args[1]),args.count==4, let x=Double(args[2]),let y=Double(args[3]),x.isFinite,y.isFinite {
    let p=CGPoint(x:bounds.minX+x,y:bounds.minY+y);guard bounds.contains(p) else{fail("Точка вне окна")}
    var hit:AXUIElement?;guard AXUIElementCopyElementAtPosition(AXUIElementCreateSystemWide(),Float(p.x),Float(p.y),&hit) == .success, let node=hit else{fail("Элемент недоступен")}
    guard CFEqual(node,window) || attr(node,"AXWindow").map({ CFEqual($0,window) }) == true else{fail("Точка перекрыта другим окном; нажатия нет")}
    let role=attr(node,"AXRole") as? String ?? "unknown"
    if args[1]=="click" {
        guard app.isActive, !["AXSecureTextField","AXTextField","AXTextArea"].contains(role) else{fail("Активируйте окно; поля ввода оставлены человеку")}
        guard let down=CGEvent(mouseEventSource:nil,mouseType:.leftMouseDown,mouseCursorPosition:p,mouseButton:.left), let up=CGEvent(mouseEventSource:nil,mouseType:.leftMouseUp,mouseCursorPosition:p,mouseButton:.left) else {fail("Событие мыши недоступно")}
        down.post(tap:.cghidEventTap); up.post(tap:.cghidEventTap)
    }
    try output(["x":x,"y":y,"role":role,"click_dispatched":args[1]=="click"])
} else {fail("Ожидается map, image FILE, point X Y или click X Y")}
