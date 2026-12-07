// OCR selected PDF pages with Apple's on-device Vision framework (macOS only).
//
// Usage: swift vision_ocr.swift <page> [<page> ...] < document.pdf
// Reads the PDF from stdin (the caller verifies its checksum first) and writes
// one JSON object to stdout. Nothing leaves the machine and nothing is cached.

import AppKit
import Foundation
import PDFKit
import Vision

let languages = ["vi-VT", "en-US"]
let renderScale: CGFloat = 300.0 / 72.0
let maxPixels: CGFloat = 4200

func fail(_ message: String) -> Never {
    FileHandle.standardError.write((message + "\n").data(using: .utf8)!)
    exit(2)
}

let data = FileHandle.standardInput.readDataToEndOfFile()
guard let document = PDFDocument(data: data) else { fail("INVALID_PDF") }
if document.isEncrypted { fail("ENCRYPTED_PDF") }
let pages = CommandLine.arguments.dropFirst().map { argument -> Int in
    guard let page = Int(argument), page >= 1, page <= document.pageCount else {
        fail("INVALID_PAGE")
    }
    return page
}

func render(_ page: PDFPage) -> CGImage? {
    let box = page.bounds(for: .mediaBox)
    let rotated = page.rotation % 180 != 0
    var size = CGSize(
        width: (rotated ? box.height : box.width) * renderScale,
        height: (rotated ? box.width : box.height) * renderScale
    )
    let largest = max(size.width, size.height)
    if largest > maxPixels {
        size = CGSize(width: size.width * maxPixels / largest, height: size.height * maxPixels / largest)
    }
    return page.thumbnail(of: size, for: .mediaBox)
        .cgImage(forProposedRect: nil, context: nil, hints: nil)
}

var results: [[String: Any]] = []
for number in pages {
    guard let page = document.page(at: number - 1), let image = render(page) else {
        fail("RENDER_FAILED")
    }
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.recognitionLanguages = languages
    request.usesLanguageCorrection = true
    do {
        try VNImageRequestHandler(cgImage: image, options: [:]).perform([request])
    } catch {
        fail("OCR_FAILED")
    }
    // Reading order: top to bottom (Vision's origin is bottom-left), then left to right.
    let lines = (request.results ?? [])
        .compactMap { observation -> (CGRect, VNRecognizedText)? in
            guard let best = observation.topCandidates(1).first else { return nil }
            return (observation.boundingBox, best)
        }
        .sorted { a, b in
            abs(a.0.midY - b.0.midY) > 0.01 ? a.0.midY > b.0.midY : a.0.minX < b.0.minX
        }
    let characters = lines.reduce(0) { $0 + $1.1.string.count }
    let weighted = lines.reduce(0.0) { $0 + Double($1.1.confidence) * Double($1.1.string.count) }
    results.append([
        "page": number,
        "text": lines.map { $0.1.string }.joined(separator: "\n"),
        "lines": lines.count,
        "confidence": characters > 0 ? weighted / Double(characters) : 0.0,
    ])
}

let os = ProcessInfo.processInfo.operatingSystemVersion
let output: [String: Any] = [
    "engine": "apple-vision",
    "engine_version": "VNRecognizeTextRequest r\(VNRecognizeTextRequest.currentRevision); macOS \(os.majorVersion).\(os.minorVersion)",
    "languages": languages,
    "pages": results,
]
FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject: output, options: [.sortedKeys]))
