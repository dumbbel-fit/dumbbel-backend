# Steps and calories from Health Connect and Apple HealthKit

For the native member app (Expo / React Native). The backend is ready. The app reads the phone's own all-day
numbers and sends them to DUMBBEL, and Home shows them with "Synced from Health Connect" or "Synced from Apple Health".

Both integrations are free. They read what the phone, smartwatch and other fitness apps (Google Fit, Samsung Health,
Fitbit, Apple Watch) already recorded. Counting works with DUMBBEL closed, because the phone does the counting.

The web app can't use either one (browsers have no access). It counts steps with the motion sensor only while it's
open, and lets members type a number in.

## 1. What to send

`POST /v1/me/steps` (member's bearer token):

```json
{ "date": "2026-12-05", "steps": 6240, "calories": 412, "distance_m": 5230, "source": "android" }
```

| Field | Meaning |
|---|---|
| `date` | The day in **India time** (`YYYY-MM-DD`). Today or up to 7 days back. |
| `steps` | Total steps for that day so far. **Not** the change since the last sync. |
| `calories` | Active calories burned that day so far (kcal). Optional. |
| `distance_m` | Walking and running distance that day so far, in metres. Optional. |
| `source` | `android` (Health Connect) or `ios` (HealthKit). |

- It's safe to send the same day many times. DUMBBEL keeps the highest number seen for each field, so a late or
  repeated sync never lowers anything.
- Without `calories` or `distance_m`, DUMBBEL estimates them from steps, height and weight.
- The response is the same as `GET /v1/me/health` (BMI, today, last 7 days), so you can render Home straight from it.

When to sync:
- On app open and each time the app comes back to the foreground: send today plus the last 7 days, to fill any gaps.
- Optionally every 15–30 minutes in the background (see 4).

## 2. Android: Health Connect

Library: `react-native-health-connect` with its Expo config plugin `expo-health-connect`. It needs a development or
EAS build; it won't run in Expo Go.

`app.json`:
```json
{ "expo": { "plugins": ["expo-health-connect", ["expo-build-properties", { "android": { "minSdkVersion": 26, "compileSdkVersion": 35, "targetSdkVersion": 35 } }]],
  "android": { "permissions": ["android.permission.health.READ_STEPS", "android.permission.health.READ_ACTIVE_CALORIES_BURNED", "android.permission.health.READ_DISTANCE"] } } }
```

```ts
import { initialize, getSdkStatus, SdkAvailabilityStatus, requestPermission, aggregateRecord, openHealthConnectSettings } from 'react-native-health-connect';

export async function readAndroidDay(day: Date) {           // day = midnight India time
  if ((await getSdkStatus()) !== SdkAvailabilityStatus.SDK_AVAILABLE) return null;  // ask them to install Health Connect (Android 13 and below)
  await initialize();
  const range = { operator: 'between' as const, startTime: day.toISOString(), endTime: new Date(+day + 864e5).toISOString() };
  const [s, c, d] = await Promise.all([
    aggregateRecord({ recordType: 'Steps', timeRangeFilter: range }),
    aggregateRecord({ recordType: 'ActiveCaloriesBurned', timeRangeFilter: range }),
    aggregateRecord({ recordType: 'Distance', timeRangeFilter: range }),
  ]);
  return { steps: s.COUNT_TOTAL ?? 0, calories: Math.round(c.ACTIVE_CALORIES_TOTAL?.inKilocalories ?? 0) || undefined,
           distance_m: Math.round(d.DISTANCE?.inMeters ?? 0) || undefined };
}
// first time, from a button: requestPermission([{accessType:'read',recordType:'Steps'},{accessType:'read',recordType:'ActiveCaloriesBurned'},{accessType:'read',recordType:'Distance'}])
```

- **Use `aggregateRecord`, not a sum of raw records.** Health Connect removes duplicates when the phone and a watch
  both counted the same walk; adding up raw records double-counts.
- Android 14 and later have Health Connect built in. Android 9–13 need the Health Connect app from Play Store.
- **Google Play:** fill in the Health apps declaration (Play Console → App content → Health apps), and link a privacy
  policy that says what's read and why. The plugin adds the privacy-policy screen that Health Connect requires.

## 3. iPhone: Apple HealthKit

Library: `@kingstinct/react-native-healthkit` (it has an Expo config plugin). It needs a development or EAS build.

`app.json`:
```json
{ "expo": { "plugins": [["@kingstinct/react-native-healthkit", { "NSHealthShareUsageDescription": "DUMBBEL shows your steps and calories burned on your home screen.", "background": true }]] } }
```

```ts
import { requestAuthorization, queryStatisticsForQuantity } from '@kingstinct/react-native-healthkit';

const READ = ['HKQuantityTypeIdentifierStepCount', 'HKQuantityTypeIdentifierActiveEnergyBurned', 'HKQuantityTypeIdentifierDistanceWalkingRunning'] as const;
export async function readIosDay(day: Date) {
  await requestAuthorization({ toRead: READ });              // shows Apple's sheet the first time only
  const to = new Date(+day + 864e5);
  const sum = (id: string, unit: string) => queryStatisticsForQuantity(id as any, ['cumulativeSum'], { filter: { date: { startDate: day, endDate: to } }, unit })
    .then((r) => r.sumQuantity?.quantity ?? 0);
  const [steps, kcal, m] = await Promise.all([sum(READ[0], 'count'), sum(READ[1], 'kcal'), sum(READ[2], 'm')]);
  return { steps: Math.round(steps), calories: Math.round(kcal) || undefined, distance_m: Math.round(m) || undefined };
}
```

- **Use statistics (`cumulativeSum`), not a sum of samples.** HealthKit then counts iPhone and Apple Watch steps once.
- Apple never says whether the member refused read access; refused data just comes back as 0. Show "Enter steps" as a
  fallback, and a hint to check Settings → Health → Data Access → DUMBBEL.
- **App Store:** turn on the HealthKit capability, describe the use in App Review notes, never use health data for ads,
  and list it in the privacy policy and the App Privacy section ("Health & Fitness", linked to the user, not used for tracking).

## 4. Background updates (optional)

- Android: `expo-background-fetch` / `expo-task-manager` every 15–30 minutes, calling `readAndroidDay(today)` and
  POSTing it. Reading Health Connect in the background also needs the `READ_HEALTH_DATA_IN_BACKGROUND` permission.
- iOS: HealthKit background delivery (`enableBackgroundDelivery` for step count, hourly) plus an observer query that
  runs the same read and POST.
- Without background updates the numbers are still right: they catch up the moment the app opens.

## 5. India date helper

```ts
const istMidnight = (offsetDays = 0) => {
  const ymd = new Date(Date.now() + 5.5 * 36e5 - offsetDays * 864e5).toISOString().slice(0, 10);   // YYYY-MM-DD in India
  return { ymd, start: new Date(`${ymd}T00:00:00+05:30`) };
};
// for (let i = 0; i < 8; i++) { const { ymd, start } = istMidnight(i); const r = await readDay(start); if (r?.steps) await api.post('/v1/me/steps', { date: ymd, ...r, source: Platform.OS }); }
```

`Platform.OS` is `android` or `ios`, which matches `source`.

Tested by `tests/health_e2e.py` (steps, phone calories and distance used as-is, highest value kept, limits).
