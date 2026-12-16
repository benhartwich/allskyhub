import 'package:allskyhub_app/api/hub_client.dart';
import 'package:flutter_test/flutter_test.dart';

void main() {
  Map<String, dynamic> period() => {
    'label': 'Mar',
    'nights': 0,
    'clear_nights': 0,
    'clear_hours': 0.0,
    'best_sqm': null,
    'meteors': 0,
    'aurora': 0,
    'storms': 0,
  };

  test('estimated nights stay apart from measured ones (SPEC §6.7)', () {
    final p = StatsPeriod.fromJson({
      ...period(),
      'estimated_nights': 9,
      'estimated_clear_nights': 6,
      'estimated_hours': 42.5,
      'unjudged_nights': 2,
    });
    expect(p.clearHours, 0);
    expect(p.estimatedNights, 9);
    expect(p.estimatedClearNights, 6);
    expect(p.estimatedHours, 42.5);
    expect(p.unjudgedNights, 2);
  });

  test('a hub without estimates', () {
    final p = StatsPeriod.fromJson(period());
    expect(p.estimatedNights, 0);
    expect(p.estimatedHours, 0);
    expect(p.unjudgedNights, 0);
  });
}
