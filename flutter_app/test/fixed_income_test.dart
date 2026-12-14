import 'dart:async';
import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_app/fixed_income.dart';
import 'package:flutter_app/main.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';

Map<String, dynamic> fixture() => {
  'bonds': {
    'status': 'stale',
    'updated_at': '2026-12-14T19:21:16Z',
    'data': [
      {
        'ticker': 'FG152028S1',
        'name': 'FGN 15% 2028 Series 1',
        'issuer': 'Federal Government of Nigeria',
        'issuer_type': 'sovereign',
        'bond_type': 'govt_local',
        'currency': 'NGN',
        'coupon_rate': 15,
        'clean_price': 80.5,
        'yield_to_maturity': null,
        'maturity_date': '2099-12-31',
        'latest_quote_date': '2026-12-14',
        'source_url': 'https://ngxgroup.com/bonds-details/?symbol=FG152028S1',
      },
      {
        'ticker': 'EURO2030',
        'name': 'Nigeria Eurobond',
        'bond_type': 'eurobond',
        'currency': 'USD',
        'coupon_rate': 7.5,
        'maturity_date': '2099-01-01',
      },
      {
        'ticker': 'SUKUK2027',
        'name': 'FGN Sukuk',
        'bond_type': 'sukuk',
        'currency': 'NGN',
      },
      {
        'ticker': 'OLD',
        'name': 'Matured bond',
        'bond_type': 'corporate',
        'currency': 'NGN',
        'maturity_date': '2000-01-01',
      },
    ],
  },
  'auctions': {
    'status': 'current',
    'updated_at': '2026-12-14T19:40:10Z',
    'data': [
      for (final days in [91, 182, 364])
        {
          'instrument_type': 'tbill',
          'tenor_days': days,
          'auction_date': '2026-12-09',
          'stop_rate': days == 91
              ? 16.34
              : days == 182
              ? 16.49
              : 16.99,
          'currency': 'NGN',
          'maturity_date': '2027-03-11',
          'settlement_date': null,
          'subscription_rate': 59.44,
          'low_rate': 15.0,
          'high_rate': 16.34,
        },
      {
        'instrument_type': 'cp',
        'tenor_days': 999,
        'auction_date': '2026-12-10',
        'stop_rate': 99.0,
        'currency': 'NGN',
      },
      {
        'instrument_type': 'tbill',
        'tenor_days': 91,
        'auction_date': '2026-12-02',
        'stop_rate': 16.29,
        'currency': 'NGN',
      },
    ],
  },
};

void main() {
  testWidgets('large text and currency search filters stay usable', (
    tester,
  ) async {
    await tester.binding.setSurfaceSize(const Size(320, 900));
    addTearDown(() => tester.binding.setSurfaceSize(null));
    await tester.pumpWidget(
      MaterialApp(
        builder: (context, child) => MediaQuery(
          data: MediaQuery.of(
            context,
          ).copyWith(textScaler: const TextScaler.linear(1.5)),
          child: child!,
        ),
        home: FixedIncomeScreen(
          initiallyBonds: true,
          load: () async => FixedIncomeBundle.fromJson(fixture()),
        ),
      ),
    );
    await tester.pumpAndSettle();
    await tester.ensureVisible(find.text('All currencies'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('All currencies'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('USD').last);
    await tester.pumpAndSettle();
    expect(find.text('FGN 15% 2028 Series 1'), findsNothing);
    expect(find.text('Nigeria Eurobond'), findsOneWidget);
    await tester.ensureVisible(find.byType(TextFormField));
    await tester.pumpAndSettle();
    await tester.enterText(find.byType(TextFormField), 'absent');
    await tester.pumpAndSettle();
    expect(find.text('No bonds match this selection.'), findsOneWidget);
    expect(tester.takeException(), isNull);
  });
  test('latest Treasury bills exclude other auction instruments', () {
    final data = FixedIncomeBundle.fromJson(fixture());
    expect(data.latestBills.map((r) => r['tenor_days']), [91, 182, 364]);
    expect(data.bills.length, 4);
    expect(
      bondCategory({'bond_type': 'govt_local', 'issuer_type': 'sub-sovereign'}),
      'State bonds',
    );
    expect(
      bondCategory({'bond_type': 'govt_local', 'issuer_type': 'sovereign'}),
      'FGN bonds',
    );
  });

  test('API requests app backend only', () async {
    final api = ApiClient(
      'https://api.example.test',
      client: MockClient((request) async {
        expect(request.url.host, 'api.example.test');
        expect(request.url.path, '/market/fixed-income');
        return http.Response(jsonEncode(fixture()), 200);
      }),
    );
    expect((await api.fixedIncome()).latestBills.length, 3);
  });

  for (final width in [320.0, 390.0, 1280.0]) {
    for (final dark in [false, true]) {
      testWidgets('bills and bond filters at $width dark=$dark', (
        tester,
      ) async {
        await tester.binding.setSurfaceSize(Size(width, 900));
        addTearDown(() => tester.binding.setSurfaceSize(null));
        await tester.pumpWidget(
          MaterialApp(
            theme: ThemeData(
              brightness: dark ? Brightness.dark : Brightness.light,
            ),
            home: FixedIncomeScreen(
              load: () async => FixedIncomeBundle.fromJson(fixture()),
            ),
          ),
        );
        await tester.pumpAndSettle();
        expect(find.text('16.34%'), findsOneWidget);
        expect(find.text('99.00%'), findsNothing);
        await tester.tap(find.text('Latest auction'));
        await tester.pumpAndSettle();
        await tester.tap(find.text('2 Dec 2026').last);
        await tester.pumpAndSettle();
        expect(find.text('16.29%'), findsOneWidget);
        expect(find.text('16.34%'), findsNothing);
        await tester.tap(find.text('Bonds'));
        await tester.pumpAndSettle();
        expect(find.text('Refresh pending'), findsOneWidget);
        expect(find.text('Matured bond'), findsNothing);
        await tester.tap(find.text('All bonds'));
        await tester.pumpAndSettle();
        await tester.tap(find.text('FGN bonds').last);
        await tester.pumpAndSettle();
        expect(find.text('FGN 15% 2028 Series 1'), findsOneWidget);
        expect(find.text('Nigeria Eurobond'), findsNothing);
        await tester.ensureVisible(find.text('Bond details'));
        await tester.pumpAndSettle();
        await tester.tap(find.text('Bond details'));
        await tester.pumpAndSettle();
        expect(find.byType(AlertDialog), findsOneWidget);
        expect(find.text('NGX source'), findsOneWidget);
        expect(find.text('Not available'), findsWidgets);
        await tester.tap(find.text('Close'));
        await tester.pumpAndSettle();
        expect(tester.takeException(), isNull);
      });
    }
  }

  testWidgets('home preview navigates to fixed income and returns', (
    tester,
  ) async {
    final data = FixedIncomeBundle.fromJson(fixture());
    await tester.pumpWidget(
      MaterialApp(
        home: Scaffold(
          body: ListView(
            children: [
              FixedIncomePreview(
                future: Future.value(data),
                load: () async => data,
              ),
            ],
          ),
        ),
      ),
    );
    await tester.pumpAndSettle();
    await tester.tap(find.text('Explore fixed income'));
    await tester.pumpAndSettle();
    expect(find.byType(FixedIncomeScreen), findsOneWidget);
    await tester.pageBack();
    await tester.pumpAndSettle();
    expect(find.byType(FixedIncomePreview), findsOneWidget);
  });

  testWidgets('loading failure retries and unavailable data is not zero', (
    tester,
  ) async {
    final pending = Completer<FixedIncomeBundle>();
    var calls = 0;
    await tester.pumpWidget(
      MaterialApp(
        home: FixedIncomeScreen(
          load: () {
            calls++;
            return calls == 1
                ? pending.future
                : Future.value(FixedIncomeBundle.fromJson({}));
          },
        ),
      ),
    );
    await tester.pump();
    expect(find.byType(CircularProgressIndicator), findsOneWidget);
    pending.completeError(Exception('offline'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Try again'));
    await tester.pumpAndSettle();
    expect(find.text('Awaiting first sync'), findsOneWidget);
    expect(find.text('Data has not been synced yet.'), findsOneWidget);
    expect(find.text('0.00%'), findsNothing);
  });
}
