import AppKit

let dimension = 1024
guard let bitmap = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: dimension, pixelsHigh: dimension,
                                    bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
                                    colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0),
      let context = NSGraphicsContext(bitmapImageRep: bitmap) else { exit(1) }
NSGraphicsContext.saveGraphicsState()
NSGraphicsContext.current = context
let canvas = NSBezierPath(roundedRect: NSRect(x: 100, y: 100, width: 824, height: 824),
                          xRadius: 190, yRadius: 190)
let shadow = NSShadow()
shadow.shadowOffset = NSSize(width: 0, height: -11)
shadow.shadowBlurRadius = 30
shadow.shadowColor = NSColor.black.withAlphaComponent(0.28)
shadow.set()
NSColor(srgbRed: 0.08, green: 0.24, blue: 0.40, alpha: 1).setFill()
canvas.fill()
NSGraphicsContext.restoreGraphicsState()
NSGraphicsContext.saveGraphicsState()
NSGraphicsContext.current = context
let teal = NSColor(srgbRed: 0.13, green: 0.47, blue: 0.55, alpha: 1)
let navy = NSColor(srgbRed: 0.07, green: 0.19, blue: 0.33, alpha: 1)
NSGradient(starting: navy, ending: teal)?.draw(in: canvas, angle: 58)
let doc = NSBezierPath(roundedRect: NSRect(x: 303, y: 245, width: 415, height: 535), xRadius: 48, yRadius: 48)
NSColor.white.withAlphaComponent(0.94).setFill()
doc.fill()
for (index, length) in [232.0, 267.0, 180.0].enumerated() {
    let y = 641.0 - CGFloat(index * 73)
    let line = NSBezierPath(roundedRect: NSRect(x: 378, y: y, width: length, height: 21), xRadius: 10, yRadius: 10)
    navy.withAlphaComponent(index == 0 ? 0.68 : 0.36).setFill()
    line.fill()
}
let seal = NSBezierPath(ovalIn: NSRect(x: 567, y: 186, width: 235, height: 235))
navy.setFill()
seal.fill()
NSColor.white.withAlphaComponent(0.94).setStroke()
seal.lineWidth = 13
seal.stroke()
let check = NSBezierPath()
check.move(to: NSPoint(x: 632, y: 303))
check.line(to: NSPoint(x: 671, y: 263))
check.line(to: NSPoint(x: 740, y: 337))
check.lineWidth = 25
check.lineCapStyle = .round
check.lineJoinStyle = .round
NSColor(srgbRed: 0.60, green: 0.91, blue: 0.84, alpha: 1).setStroke()
check.stroke()
NSGraphicsContext.restoreGraphicsState()
guard let png = bitmap.representation(using: .png, properties: [:]) else { exit(2) }
try png.write(to: URL(fileURLWithPath: CommandLine.arguments[1]))
