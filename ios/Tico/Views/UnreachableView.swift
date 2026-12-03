import SwiftUI

/// A company's page could not load: say so plainly over the page's own color, never a white screen.
struct UnreachableView: View {
    let name: String
    let message: String
    let retry: () -> Void
    let switchCompany: () -> Void

    var body: some View {
        ContentUnavailableView {
            Label("Can't reach \(name)", systemImage: "wifi.exclamationmark")
        } description: {
            Text(message)
        } actions: {
            Button("Try again", action: retry).buttonStyle(.borderedProminent)
            Button("Switch company", action: switchCompany)
        }
        .background(Color(uiColor: .systemBackground))
    }
}
