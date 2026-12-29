import LiveKit
import SwiftUI

/// A shared screen coming in, full screen and natively drawn. Pinch to zoom; the call goes on behind the sheet.
/// Phones only ever receive a screen.
struct ScreenShareSheet: View {
    @Environment(AppModel.self) private var app
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        NavigationStack {
            ZStack {
                Color.black.ignoresSafeArea()
                if let track = app.calls.screenTrack {
                    SwiftUIVideoView(track, layoutMode: .fit, pinchToZoomOptions: [.zoomIn, .zoomOut])
                        .id(ObjectIdentifier(track))
                        .ignoresSafeArea(edges: .bottom)
                } else {
                    ContentUnavailableView("The screen share ended", systemImage: "rectangle.on.rectangle.slash")
                        .foregroundStyle(.white)
                }
            }
            .navigationTitle("Shared screen")
            .navigationBarTitleDisplayMode(.inline)
            .toolbarBackground(.visible, for: .navigationBar)
            .toolbarColorScheme(.dark, for: .navigationBar)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) { Button("Done") { dismiss() } }
            }
        }
    }
}
