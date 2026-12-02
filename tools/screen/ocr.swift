// SPDX-License-Identifier: GPL-3.0-or-later
// Copyright (C) 2026 The webssh authors
//
// screen-ocr IMAGE: the lines of text macOS's own text recognition (Vision) finds in IMAGE, as one JSON array
// [{"text": "...", "x": .., "y": .., "w": .., "h": ..}] in the image's pixels, top-left origin. screen.py uses it
// for `click --expect TEXT`: before a click, the words at that point must be the ones the agent means. English and
// Simplified Chinese. Nothing leaves the Mac; no permission is needed (it reads an image file).
import Foundation
import Vision
import ImageIO

let arguments = CommandLine.arguments
guard arguments.count == 2,
      let source = CGImageSourceCreateWithURL(URL(fileURLWithPath: arguments[1]) as CFURL, nil),
      let image = CGImageSourceCreateImageAtIndex(source, 0, nil) else {
    FileHandle.standardError.write("usage: screen-ocr IMAGE (a PNG or JPEG)\n".data(using: .utf8)!)
    exit(2)
}
let width = CGFloat(image.width), height = CGFloat(image.height)
let request = VNRecognizeTextRequest()
request.recognitionLevel = .accurate
request.recognitionLanguages = ["zh-Hans", "en-US"]
request.usesLanguageCorrection = false
do {
    try VNImageRequestHandler(cgImage: image, options: [:]).perform([request])
} catch {
    FileHandle.standardError.write("text recognition failed: \(error.localizedDescription)\n".data(using: .utf8)!)
    exit(1)
}
var lines: [[String: Any]] = []
for observation in request.results ?? [] {
    guard let best = observation.topCandidates(1).first else { continue }
    let box = observation.boundingBox  // normalised, bottom-left origin
    lines.append([
        "text": best.string,
        "x": Int((box.minX * width).rounded()),
        "y": Int(((1 - box.maxY) * height).rounded()),
        "w": Int((box.width * width).rounded()),
        "h": Int((box.height * height).rounded()),
    ])
}
let data = try! JSONSerialization.data(withJSONObject: lines, options: [])
FileHandle.standardOutput.write(data)
FileHandle.standardOutput.write("\n".data(using: .utf8)!)
