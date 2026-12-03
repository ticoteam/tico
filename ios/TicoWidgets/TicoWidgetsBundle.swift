import SwiftUI
import WidgetKit

@main
struct TicoWidgetsBundle: WidgetBundle {
    var body: some Widget {
        LauncherWidget()
        CompanyWidget()
        CallLiveActivity()
    }
}

/// The widgets read the App Group snapshot only: names, initials, signed out and order. They hold no counts (nothing
/// pushes fresh ones), so they never go stale; the app reloads their timelines whenever the list changes.
struct CompaniesEntry: TimelineEntry {
    let date: Date
    let companies: [CompanyEntity]
}

struct WidgetMark: View {
    let company: CompanyEntity
    var size: CGFloat

    var body: some View {
        Text(company.initial)
            .font(.system(size: size * 0.45, weight: .semibold, design: .rounded))
            .foregroundStyle(.white)
            .frame(width: size, height: size)
            .background(Color(red: 0.36, green: 0.66, blue: 0.47), in: RoundedRectangle(cornerRadius: size * 0.28, style: .continuous))
    }
}

func companyURL(_ id: String) -> URL {
    var parts = URLComponents()
    parts.scheme = "tico"
    parts.host = "open"
    parts.queryItems = [URLQueryItem(name: "company", value: id)]
    return parts.url ?? URL(string: "tico://open")!
}

let widgetBackground = Color(red: 0.10, green: 0.14, blue: 0.13)
