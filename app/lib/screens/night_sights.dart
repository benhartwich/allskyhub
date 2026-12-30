// Names over the Milky Way picture and the list of what it shows (SPEC §5.2 "What it
// shows"). The hub places everything; the app draws it and keeps the letters readable while
// the picture is zoomed.

import 'dart:math' as math;

import 'package:flutter/material.dart';

import '../api/hub_client.dart';
import '../l10n.dart';

const _clear = Color(0xFF8CEBA5);
const _faint = Color(0xFFFACD6E);

class SightsPainter extends CustomPainter {
  SightsPainter(this.sights, this.zoom) : super(repaint: zoom);

  final NightSights sights;
  final TransformationController zoom;

  /// From this width on (in points on the screen, zoomed) there is room for the names of
  /// stars and constellations too.
  static const roomFrom = 640.0;

  @override
  void paint(Canvas canvas, Size size) {
    final scale = math.min(size.width, size.height) / sights.side;
    final zoomed = zoom.value.getMaxScaleOnAxis();
    final all = sights.side * scale * zoomed >= roomFrom;
    final stroke = Paint()
      ..style = PaintingStyle.stroke
      ..strokeWidth = 1.2 / zoomed
      ..color = const Color(0x9996B9FF);
    for (final l in sights.lines) {
      canvas.drawLine(
        Offset(l[0], l[1]) * scale,
        Offset(l[2], l[3]) * scale,
        stroke,
      );
    }
    stroke.strokeWidth = 1.8 / zoomed;
    for (final r in sights.rings) {
      final box = Rect.fromCircle(
        center: Offset(r.x, r.y) * scale,
        radius: r.r * scale,
      );
      stroke.color = r.faint ? _faint : _clear;
      if (r.faint) {
        // Dashed, so clear and faint differ without the colour too.
        const parts = 10;
        for (var i = 0; i < parts; i++) {
          canvas.drawArc(
            box,
            2 * math.pi * i / parts,
            math.pi * 1.1 / parts,
            false,
            stroke,
          );
        }
      } else {
        canvas.drawOval(box, stroke);
      }
    }
    // Letters are larger here than where the hub placed them: a name that would cover an
    // earlier one waits until the picture is zoomed.
    final taken = <Rect>[];
    for (final l in sights.labels) {
      if (!l.isFind && !all) continue;
      final colour = l.isFind
          ? (l.isFaint ? _faint : _clear)
          : l.isStar
          ? const Color(0xF2EBF0FF)
          : const Color(0xE696B9FF);
      final text = TextPainter(
        text: TextSpan(
          text: l.text,
          style: TextStyle(
            color: colour,
            fontSize: math.max(
              l.size * scale,
              (l.isFind ? 10.5 : 9.5) / zoomed,
            ),
            fontWeight: l.isFind ? FontWeight.w600 : FontWeight.w400,
            shadows: [
              Shadow(blurRadius: 3 / zoomed, color: const Color(0xE6000000)),
            ],
          ),
        ),
        textDirection: TextDirection.ltr,
      )..layout();
      final x = switch (l.anchor) {
        'start' => l.x * scale,
        'end' => l.x * scale - text.width,
        _ => l.x * scale - text.width / 2,
      };
      final inside = math.max(0.0, math.min(x, size.width - text.width));
      final box =
          Offset(inside, l.y * scale - text.height / 2) &
          Size(text.width, text.height * 0.8);
      if (!taken.any(box.overlaps)) {
        taken.add(box);
        text.paint(canvas, box.topLeft);
      }
      text.dispose();
    }
  }

  @override
  bool shouldRepaint(SightsPainter old) => old.sights != sights;
}

/// The list "What it shows", as a sheet from below.
Future<void> showSightsList(
  BuildContext context,
  NightSights sights,
) => showModalBottomSheet<void>(
  context: context,
  isScrollControlled: true,
  showDragHandle: true,
  builder: (context) => DraggableScrollableSheet(
    expand: false,
    initialChildSize: 0.6,
    maxChildSize: 0.92,
    builder: (context, scroll) => ListView(
      controller: scroll,
      padding: const EdgeInsets.fromLTRB(20, 0, 20, 32),
      children: [
        Text(
          tr('Das ist zu sehen', 'What it shows'),
          style: Theme.of(context).textTheme.titleLarge,
        ),
        const SizedBox(height: 8),
        if (sights.finds.isEmpty)
          Text(
            tr(
              'Galaxien, Sternhaufen, Nebel oder Planeten heben sich in diesem Bild nicht ab.',
              'No galaxies, star clusters, nebulae or planets stand out in this picture.',
            ),
          ),
        for (final f in sights.finds)
          Padding(
            padding: const EdgeInsets.symmetric(vertical: 8),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(f.name, style: Theme.of(context).textTheme.titleMedium),
                Text(
                  f.clear ? f.kind : '${f.kind} · ${tr('schwach', 'faint')}',
                  style: Theme.of(context).textTheme.bodySmall,
                ),
                const SizedBox(height: 2),
                Text(f.text),
              ],
            ),
          ),
        const SizedBox(height: 8),
        Text(
          tr(
            'Der Hub vergleicht das Bild mit den Sternen des Katalogs und nennt nur, was sich an der richtigen Stelle abhebt. „Schwach“ heißt: Dort ist etwas, es können aber auch nur einzelne Sterne sein.',
            'The hub compares the picture with the catalogue’s stars and names only what stands out in the right place. “Faint” means: something is there, but it may just be single stars.',
          ),
          style: Theme.of(context).textTheme.bodySmall,
        ),
      ],
    ),
  ),
);
