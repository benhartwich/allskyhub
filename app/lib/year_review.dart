// "Mein Allsky-Jahr" (the hub's devices/year_review.py): where the app points to it. The
// review itself is the hub's web page; the app opens it signed in (auth/handoff.py).

import 'package:url_launcher/url_launcher.dart';

import 'api/hub_client.dart';

/// Opens the review's page; tests look at the address instead.
typedef OpenLink = Future<void> Function(Uri uri);

Future<void> openInAppBrowser(Uri uri) async {
  await launchUrl(uri, mode: LaunchMode.inAppBrowserView);
}

/// The year whose review is pointed to on [day]: from 15 December that year, until the
/// end of January the year before (the hub's REVEAL and LINK_UNTIL); else null.
int? reviewSeason(DateTime day) {
  if (day.month == 12 && day.day >= 15) return day.year;
  if (day.month == 1) return day.year - 1;
  return null;
}

/// Camera and year of the push message "Dein Allsky-Jahr ist da" (the hub's
/// push/notify.py: kind `year_review`, path `/cameras/<id>/jahr/<year>`); null for any
/// other message.
({String cameraId, int year})? reviewOfPush(Map<String, dynamic> data) {
  if (data['kind'] != 'year_review') return null;
  final match = RegExp(
    r'^/cameras/([a-z0-9]+)/jahr/(\d{4})$',
  ).firstMatch('${data['path'] ?? ''}');
  if (match == null) return null;
  return (cameraId: match.group(1)!, year: int.parse(match.group(2)!));
}

/// Opens the review of [cameraId] and [year], signed in for two minutes.
Future<void> openYearReview(
  HubClient client,
  String cameraId,
  int year, {
  OpenLink open = openInAppBrowser,
}) async => open(await client.yearReviewLink(cameraId, year));
