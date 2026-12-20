const { describe, it } = require("node:test");
const assert = require("node:assert/strict");

const patternTracker = require("../lib/pattern_tracker.js");

describe("pattern_tracker date parsing & snapshot summary", () => {
  it("extracts ISO dates from href, month labels, and year rollover", () => {
    assert.equal(
      patternTracker.extractIsoDate("16 Wed", "/movies/dune?frmtid=abc&fromdate=2026-12-16", "2026-12-14"),
      "2026-12-16"
    );
    assert.equal(patternTracker.extractIsoDate("Sun 27 Dec", "", "2026-12-14"), "2026-12-27");
    assert.equal(patternTracker.extractIsoDate("21 Mon", "", "2026-12-14"), "2026-12-21");
    assert.equal(patternTracker.extractIsoDate("02 Jan", "", "2026-12-28"), "2027-01-02");
    assert.equal(patternTracker.resolveTargetIsoDate({ targetDate: "27", targetMonthHint: "Dec" }, "2026-12-14"), "2026-12-27");
  });

  it("summarizes Palazzo IMAX 2D, other Chennai IMAX, and custom targets accurately in IST", () => {
    const dates = [
      { text: "20 Sun", href: "/movies/dune?fromdate=2026-12-20", is_active: true },
      { text: "21 Mon", href: "/movies/dune?fromdate=2026-12-21", is_active: false },
      { text: "22 Tue", href: "/movies/dune?fromdate=2026-12-22", is_active: false }
    ];
    const sessionsByDate = {
      "20 Sun": [
        {
          theatre_name: "PVR Palazzo, The Nexus Vijaya Mall, Chennai",
          time_text: "01:05 PM",
          format_text: "IMAX IMAX 2D",
          is_available: true
        },
        {
          theatre_name: "PVR Palazzo, The Nexus Vijaya Mall, Chennai",
          time_text: "09:40 AM",
          format_text: "IMAX 2D",
          is_available: true
        },
        {
          theatre_name: "PVR Palazzo, The Nexus Vijaya Mall, Chennai",
          time_text: "04:30 PM",
          format_text: "IMAX 2D",
          status_text: "Sold Out",
          is_available: false
        },
        {
          theatre_name: "INOX Phoenix Market City, Velachery, Chennai",
          time_text: "07:25 PM",
          format_text: "IMAX 2D",
          is_available: true
        }
      ],
      "21 Mon": [
        {
          theatre_name: "INOX Phoenix Market City, Velachery, Chennai",
          time_text: "07:25 PM",
          format_text: "IMAX 2D",
          is_available: true
        },
        {
          theatre_name: "PVR Palazzo, The Nexus Vijaya Mall, Chennai",
          time_text: "01:05 PM",
          format_text: "4DX",
          is_available: true
        }
      ],
      "22 Tue": [
        {
          theatre_name: "Vettri Theatres RGB Laser, Chrompet, Chennai",
          time_text: "07:00 PM",
          format_text: "2D",
          is_available: true
        }
      ]
    };

    const snap = patternTracker.summarizeSnapshot(dates, sessionsByDate, "2026-12-14T18:07:42Z", {
      movieTitle: "Dune: Part Three"
    });

    assert.equal(snap.local_date, "2026-12-14");
    assert.equal(snap.local_time_hhmm, "23:37");
    assert.deepEqual(snap.open_dates, ["20 Sun", "21 Mon", "22 Tue"]);
    assert.deepEqual(snap.open_iso_dates, ["2026-12-20", "2026-12-21", "2026-12-22"]);
    assert.equal(snap.total_theatres, 3);
    assert.equal(snap.imax_2d_open, true);
    assert.equal(snap.palazzo_imax_open, true);
    assert.deepEqual(snap.palazzo_showtimes_by_date["20 Sun"], ["09:40 AM", "01:05 PM"]);
    assert.deepEqual(snap.palazzo_showtimes_by_date["21 Mon"], []);
    assert.equal(snap.palazzo_available_count, 2);
    assert.equal(snap.palazzo_total_count, 3);
    assert.equal(snap.imax_available_count, 4);
    assert.equal(snap.imax_total_count, 5);
    assert.deepEqual(snap.dates[0].palazzo_all_formats, ["IMAX 2D"]);
  });
});

describe("pattern_tracker snapshot diffing & drop prediction", () => {
  it("emits NEW_DATE and PALAZZO_IMAX_OPENED events on diff and skips baseline", () => {
    const baseDates = [
      { text: "20 Sun", href: "/movies/dune?fromdate=2026-12-20" },
      { text: "21 Mon", href: "/movies/dune?fromdate=2026-12-21" }
    ];
    const snap1 = patternTracker.summarizeSnapshot(
      baseDates,
      {
        "20 Sun": [{ theatre_name: "PVR Palazzo, Nexus Vijaya Mall", time_text: "01:05 PM", format_text: "IMAX 2D" }],
        "21 Mon": [{ theatre_name: "Vettri Theatres", time_text: "07:00 PM", format_text: "2D" }]
      },
      "2026-12-14T22:00:00+05:30"
    );

    assert.deepEqual(patternTracker.diffSnapshots(null, snap1, "2026-12-14T22:00:00+05:30"), []);
    assert.deepEqual(patternTracker.diffSnapshots(snap1, snap1, "2026-12-14T22:06:00+05:30"), []);

    const snap2 = patternTracker.summarizeSnapshot(
      [...baseDates, { text: "22 Tue", href: "/movies/dune?fromdate=2026-12-22" }],
      {
        "20 Sun": [{ theatre_name: "PVR Palazzo, Nexus Vijaya Mall", time_text: "01:05 PM", format_text: "IMAX 2D" }],
        "21 Mon": [
          { theatre_name: "PVR Palazzo, Nexus Vijaya Mall", time_text: "09:40 AM", format_text: "IMAX 2D" },
          { theatre_name: "PVR Palazzo, Nexus Vijaya Mall", time_text: "01:05 PM", format_text: "IMAX 2D" }
        ],
        "22 Tue": [{ theatre_name: "Vettri Theatres", time_text: "07:00 PM", format_text: "2D" }]
      },
      "2026-12-15T10:15:00+05:30"
    );

    const events2 = patternTracker.diffSnapshots(snap1, snap2, "2026-12-15T10:15:00+05:30");
    assert.deepEqual(
      events2.map((e) => [e.event_type, e.date_label, e.local_time_hhmm, e.lead_days]),
      [
        ["PALAZZO_IMAX_OPENED", "21 Mon", "10:15", 6],
        ["NEW_DATE", "22 Tue", "10:15", 7]
      ]
    );
    assert.deepEqual(events2[0].palazzo_showtimes, ["09:40 AM", "01:05 PM"]);
  });

  it("predicts release window from observed events and handles zero-event baseline", () => {
    const emptyPred = patternTracker.predictDropWindow([], "2026-12-27");
    assert.equal(emptyPred.has_prediction, false);
    assert.equal(emptyPred.status, "collecting_baseline");

    const pred = patternTracker.predictDropWindow(
      [
        {
          event_type: "NEW_DATE",
          date_label: "22 Tue",
          date_iso: "2026-12-22",
          observed_at_iso: "2026-12-15T09:30:00+05:30",
          local_time_hhmm: "09:30",
          lead_days: 7
        },
        {
          event_type: "PALAZZO_IMAX_OPENED",
          date_label: "21 Mon",
          date_iso: "2026-12-21",
          observed_at_iso: "2026-12-15T10:00:00+05:30",
          local_time_hhmm: "10:00",
          lead_days: 6
        },
        {
          event_type: "PALAZZO_IMAX_OPENED",
          date_label: "23 Wed",
          date_iso: "2026-12-23",
          observed_at_iso: "2026-12-16T10:30:00+05:30",
          local_time_hhmm: "10:30",
          lead_days: 7
        },
        {
          event_type: "PALAZZO_IMAX_OPENED",
          date_label: "24 Thu",
          date_iso: "2026-12-24",
          observed_at_iso: "2026-12-16T11:00:00+05:30",
          local_time_hhmm: "11:00",
          lead_days: 8
        }
      ],
      "2026-12-27"
    );

    assert.equal(pred.has_prediction, true);
    assert.equal(pred.source_event_type, "PALAZZO_IMAX_OPENED");
    assert.equal(pred.earliest_time_hhmm, "10:00");
    assert.equal(pred.latest_time_hhmm, "11:00");
    assert.equal(pred.median_time_hhmm, "10:30");
    assert.equal(pred.time_window_start_hhmm, "09:30");
    assert.equal(pred.time_window_end_hhmm, "11:30");
    assert.equal(pred.predicted_open_start_date, "2026-12-19");
    assert.equal(pred.predicted_open_end_date, "2026-12-21");
  });
});

describe("pattern_tracker booking velocity & settings recommender", () => {
  function makePalazzoSnap(observedIso, avail, total) {
    const sessions = [];
    for (let i = 0; i < total; i++) {
      const isAvail = i < avail;
      sessions.push({
        theatre_name: "PVR Palazzo, The Nexus Vijaya Mall, Chennai",
        time_text: `0${i + 1}:00 PM`,
        format_text: "IMAX 2D",
        status_text: isAvail ? "Available" : "Sold Out",
        is_available: isAvail
      });
    }
    return patternTracker.summarizeSnapshot(
      [{ text: "21 Mon", href: "/movies/dune?fromdate=2026-12-21" }],
      { "21 Mon": sessions },
      observedIso
    );
  }

  it("classifies LOW, MODERATE, FAST, and HIGH_DEMAND velocity tiers", () => {
    const s0 = makePalazzoSnap("2026-12-15T10:00:00+05:30", 5, 5);
    assert.equal(patternTracker.analyzeVelocity([s0]).demand_tier, "LOW");

    const sMod = makePalazzoSnap("2026-12-15T12:00:00+05:30", 4, 5);
    const velMod = patternTracker.analyzeVelocity([s0, sMod]);
    assert.equal(velMod.demand_tier, "MODERATE");
    assert.equal(velMod.slots_filled_per_hour, 0.5);

    const sFast = makePalazzoSnap("2026-12-15T11:00:00+05:30", 2, 5);
    const velFast = patternTracker.analyzeVelocity([s0, sFast]);
    assert.equal(velFast.demand_tier, "FAST");
    assert.equal(velFast.slots_filled_per_hour, 3.0);
    assert.equal(velFast.minutes_to_50pct_full, 60.0);

    const sHot = makePalazzoSnap("2026-12-15T10:15:00+05:30", 1, 5);
    const velHot = patternTracker.analyzeVelocity([s0, sHot]);
    assert.equal(velHot.demand_tier, "HIGH_DEMAND");
    assert.equal(velHot.slots_filled_per_hour, 16.0);
    assert.equal(velHot.minutes_to_50pct_full, 15.0);
  });

  it("recommends Firefox extension jitter, window, and auto-rebook settings", () => {
    const basePred = patternTracker.predictDropWindow([], "2026-12-27");
    const recLow = patternTracker.recommendSettings(basePred, { demand_tier: "LOW" });
    assert.equal(recLow.has_drop_window, false);
    assert.equal(recLow.firefox_extension.jitterMinSeconds, 120);
    assert.equal(recLow.firefox_extension.jitterMaxSeconds, 240);
    assert.equal(recLow.firefox_extension.timeWindowMinutes, 15);
    assert.equal(recLow.firefox_extension.autoRebookOnExpire, true);

    const pred = patternTracker.predictDropWindow(
      [
        {
          event_type: "PALAZZO_IMAX_OPENED",
          date_label: "21 Mon",
          date_iso: "2026-12-21",
          observed_at_iso: "2026-12-15T10:15:00+05:30",
          local_time_hhmm: "10:15",
          lead_days: 6
        }
      ],
      "2026-12-27"
    );
    const recHigh = patternTracker.recommendSettings(pred, { demand_tier: "HIGH_DEMAND" });
    assert.equal(recHigh.has_drop_window, true);
    assert.equal(recHigh.burst_window_start_hhmm, "10:00");
    assert.equal(recHigh.burst_window_end_hhmm, "10:30");
    assert.equal(recHigh.firefox_extension.jitterMinSeconds, 15);
    assert.equal(recHigh.firefox_extension.jitterMaxSeconds, 25);
    assert.equal(recHigh.firefox_extension.timeWindowMinutes, 30);
    assert.equal(recHigh.firefox_extension.autoRebookOnExpire, true);
  });
});
