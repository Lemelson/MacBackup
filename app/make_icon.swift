// Turns square artwork into the app icon (.iconset folder): rounded macOS tile, thin light edge, soft shadow.
// Usage: swift make_icon.swift <artwork.png> <out.iconset>
import AppKit
import SwiftUI

let art = NSImage(contentsOfFile: CommandLine.arguments[1])!.cgImage(forProposedRect: nil, context: nil, hints: nil)!
let out = CommandLine.arguments[2]
try! FileManager.default.createDirectory(atPath: out, withIntermediateDirectories: true)

func render(_ px: Int) -> Data {
    let c = CGContext(data: nil, width: px, height: px, bitsPerComponent: 8, bytesPerRow: 0,
                      space: CGColorSpace(name: CGColorSpace.sRGB)!, bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
    c.interpolationQuality = .high
    let k = CGFloat(px) / 1024      // Apple's grid: an 824 px tile on a 1024 px canvas
    let tile = CGRect(x: 100 * k, y: 100 * k, width: 824 * k, height: 824 * k)
    let shape = RoundedRectangle(cornerRadius: 185.4 * k, style: .continuous).path(in: tile).cgPath
    c.saveGState()
    c.setShadow(offset: CGSize(width: 0, height: -10 * k), blur: 20 * k, color: CGColor(gray: 0, alpha: 0.3))
    c.addPath(shape); c.setFillColor(CGColor(gray: 0.2, alpha: 1)); c.fillPath()
    c.restoreGState()
    c.addPath(shape); c.clip()
    c.draw(art, in: tile)
    c.addPath(shape); c.setStrokeColor(CGColor(gray: 1, alpha: 0.18)); c.setLineWidth(4 * k); c.strokePath()
    return NSBitmapImageRep(cgImage: c.makeImage()!).representation(using: .png, properties: [:])!
}

for base in [16, 32, 128, 256, 512] {
    try! render(base).write(to: URL(filePath: "\(out)/icon_\(base)x\(base).png"))
    try! render(base * 2).write(to: URL(filePath: "\(out)/icon_\(base)x\(base)@2x.png"))
}
