import 'dart:math' as math;

import 'package:fl_chart/fl_chart.dart';
import 'package:flutter/material.dart';
import 'package:flutter_app/main.dart';
import 'package:flutter_test/flutter_test.dart';

import 'portfolio_layout_test.dart' show PortfolioFixture;

void main() {
  for (final width in [375.0, 1280.0]) {
    testWidgets('allocation row opens holding details at $width', (
      tester,
    ) async {
      await tester.binding.setSurfaceSize(Size(width, 880));
      addTearDown(() => tester.binding.setSurfaceSize(null));
      await tester.pumpWidget(
        MaterialApp(
          home: Scaffold(
            body: PortfolioScreen(
              api: PortfolioFixture(),
              hideFinancialValues: false,
              onToggleFinancialPrivacy: () async {},
            ),
          ),
        ),
      );
      await tester.pumpAndSettle();
      final row = find.byKey(const ValueKey('allocation-GTCO'));
      await tester.ensureVisible(row);
      await tester.pumpAndSettle();
      await tester.tap(row);
      await tester.pumpAndSettle();
      final detail = tester.widget<PortfolioHoldingDetail>(
        find.byType(PortfolioHoldingDetail),
      );
      expect(detail.holding?.symbol, 'GTCO');
      expect(find.text('Units purchased'), findsOneWidget);
      expect(find.text('12,500'), findsOneWidget);
      expect(
        find.byType(BottomSheet),
        width < 960 ? findsOneWidget : findsNothing,
      );
      expect(tester.takeException(), isNull);
      await tester.pumpWidget(const SizedBox.shrink());
      await tester.pumpAndSettle();
    });

    testWidgets(
      'allocation donut and grouped holdings are selectable at $width',
      (tester) async {
        await tester.binding.setSurfaceSize(Size(width, 880));
        addTearDown(() => tester.binding.setSurfaceSize(null));
        final holdings = [
          for (var i = 0; i < 7; i++)
            Holding(
              symbol: 'STOCK$i',
              name: 'Company $i',
              quantity: 1,
              avgPurchasePrice: (7 - i) * 10,
              totalCost: (7 - i) * 10,
              totalValue: null,
              profitLoss: null,
            ),
        ];
        Holding? selected;
        await tester.pumpWidget(
          MaterialApp(
            home: Scaffold(
              body: SingleChildScrollView(
                child: PortfolioAllocation(
                  holdings: holdings,
                  onSelect: (h) => selected = h,
                ),
              ),
            ),
          ),
        );
        await tester.pumpAndSettle();
        final center = tester.getCenter(find.byType(PieChart));
        await tester.tapAt(center + const Offset(49, -49));
        await tester.pumpAndSettle();
        expect(selected?.symbol, 'STOCK0');
        selected = null;
        // Hover and tapping the donut hole must not open a holding.
        await tester.tapAt(center);
        await tester.pumpAndSettle();
        expect(selected, isNull);
        final other = find.byKey(const ValueKey('allocation-Other holdings'));
        await tester.tap(other);
        await tester.pumpAndSettle();
        expect(find.byType(AlertDialog), findsOneWidget);
        expect(find.widgetWithText(ListTile, 'STOCK4'), findsOneWidget);
        expect(find.widgetWithText(ListTile, 'STOCK0'), findsNothing);
        await tester.tap(find.widgetWithText(ListTile, 'STOCK6'));
        await tester.pumpAndSettle();
        expect(selected?.symbol, 'STOCK6');
        expect(find.byType(AlertDialog), findsNothing);
        selected = null;
        // The grouped wedge offers the same chooser as the legend row.
        final angle = (-90 + (220 + 30) / 280 * 360) * math.pi / 180;
        await tester.tapAt(
          center + Offset(70 * math.cos(angle), 70 * math.sin(angle)),
        );
        await tester.pumpAndSettle();
        expect(find.byType(AlertDialog), findsOneWidget);
        await tester.tap(find.text('Close'));
        await tester.pumpAndSettle();
        expect(selected, isNull);
        expect(tester.takeException(), isNull);
      },
    );
  }
}
