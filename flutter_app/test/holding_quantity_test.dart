import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter_app/main.dart';
import 'package:flutter_test/flutter_test.dart';

import 'portfolio_layout_test.dart' show PortfolioFixture;

void main() {
  for (final width in [375.0, 1280.0]) {
    testWidgets('purchased units remain available without a quote at $width', (
      tester,
    ) async {
      await tester.binding.setSurfaceSize(Size(width, 880));
      addTearDown(() => tester.binding.setSurfaceSize(null));
      final pending = Completer<StockDetailBundle>();
      Future<void> render(String symbol, double quantity) async {
        await tester.pumpWidget(
          MaterialApp(
            home: Scaffold(
              body: SingleChildScrollView(
                child: PortfolioHoldingDetail(
                  holding: Holding(
                    symbol: symbol,
                    quantity: quantity,
                    avgPurchasePrice: 11.16,
                    totalCost: quantity * 11.16,
                    totalValue: null,
                    profitLoss: null,
                  ),
                  api: PortfolioFixture(),
                  detailFuture: pending.future,
                  selectedRange: StockHistoryRange.oneYear,
                  onRangeSelected: (_) {},
                ),
              ),
            ),
          ),
        );
        await tester.pump();
      }

      await render('FIDELITYBK', 20390);
      expect(find.text('Units purchased'), findsOneWidget);
      expect(find.text('20,390'), findsOneWidget);
      expect(find.text('Waiting for a verified share price.'), findsOneWidget);
      await render('GTCO', 12500.1256);
      expect(find.text('12,500.1256'), findsOneWidget);
      expect(find.text('20,390'), findsNothing);
      // An unavailable chart must not hide the saved position quantity.
      pending.completeError(Exception('Market data unavailable'));
      await tester.pumpAndSettle();
      expect(find.text('12,500.1256'), findsOneWidget);
      expect(tester.takeException(), isNull);
    });
  }
}
