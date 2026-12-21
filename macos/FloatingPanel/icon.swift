import AppKit
let destination = URL(fileURLWithPath: CommandLine.arguments[1])
for size in [16,32,128,256,512] {
    for scale in 1...2 {
        let n = size * scale
        let rep = NSBitmapImageRep(bitmapDataPlanes:nil, pixelsWide:n, pixelsHigh:n, bitsPerSample:8, samplesPerPixel:4, hasAlpha:true, isPlanar:false, colorSpaceName:.deviceRGB, bytesPerRow:0, bitsPerPixel:0)!
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep:rep)
        let tx = NSAffineTransform()
        tx.scale(by:CGFloat(n)/100)
        tx.concat()
        let bg = NSBezierPath(roundedRect:NSRect(x:8,y:8,width:84,height:84), xRadius:20,yRadius:20)
        NSGradient(starting:NSColor(srgbRed:99/255,green:102/255,blue:241/255,alpha:1),
                   ending:NSColor(srgbRed:124/255,green:58/255,blue:237/255,alpha:1))!.draw(in:bg,angle:-45)
        NSColor.white.setStroke()
        let env = NSBezierPath(roundedRect:NSRect(x:23,y:30,width:54,height:40),xRadius:6,yRadius:6)
        env.lineWidth=5
        env.stroke()
        let fold = NSBezierPath()
        fold.move(to:NSPoint(x:24,y:64))
        fold.line(to:NSPoint(x:50,y:46))
        fold.line(to:NSPoint(x:76,y:64))
        fold.lineWidth=5
        fold.lineJoinStyle = .round
        fold.stroke()
        NSGraphicsContext.restoreGraphicsState()
        let suffix = scale == 1 ? "" : "@2x"
        let name = "icon_\(size)x\(size)\(suffix).png"
        try rep.representation(using:.png, properties:[:])!.write(to:destination.appendingPathComponent(name))
    }
}
