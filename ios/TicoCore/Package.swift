// swift-tools-version:5.9
// The iOS app's pure logic, ported from desktop/src/main: no UIKit, no WebKit, so `swift test` runs it on a Mac.
import PackageDescription

let package = Package(
    name: "TicoCore",
    platforms: [.iOS("17.4"), .macOS(.v14)],
    products: [.library(name: "TicoCore", targets: ["TicoCore"])],
    targets: [
        .target(name: "TicoCore"),
        .testTarget(name: "TicoCoreTests", dependencies: ["TicoCore"]),
    ]
)
