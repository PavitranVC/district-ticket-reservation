const { describe, it } = require("node:test");
const assert = require("node:assert/strict");

const theatres = require("../lib/theatres.js");
const matcher = require("../lib/matcher.js");

describe("theatres presets and config normalization", () => {
  it("contains all expected Chennai and Vellore theatres", () => {
    const chennai = theatres.getTheatresByRegion("Chennai");
    const vellore = theatres.getTheatresByRegion("Vellore");
    assert.equal(chennai.length, 10);
    assert.equal(vellore.length, 5);
    assert.equal(theatres.getTheatresByRegion("Chennai + Vellore").length, 15);
  });

  it("normalizes invalid jitter bounds, seatCount, zero window, hold wait, autoRebookOnExpire, authKey, and ntfyTopic", () => {
    const defaults = theatres.normalizeConfig({});
    assert.equal(defaults.seatHoldMinutes, 8);
    assert.equal(defaults.autoRebookOnExpire, true);
    assert.equal(defaults.patternWatchEnabled, false);
    assert.equal(defaults.remoteControlEnabled, true);
    assert.match(defaults.authKey, /^dtk_[0-9a-f]{64}$/);
    assert.equal(defaults.remotePin, defaults.authKey);

    const cfg = theatres.normalizeConfig({
      jitterMinSeconds: 90,
      jitterMaxSeconds: 20,
      seatCount: 99,
      timeWindowMinutes: 0,
      seatHoldMinutes: 0,
      autoRebookOnExpire: false,
      patternWatchEnabled: true,
      remoteControlEnabled: false,
      remotePin: " 987654 ",
      ntfyTopic: " ///my secret topic!! "
    });
    assert.equal(cfg.jitterMinSeconds, 90);
    assert.equal(cfg.jitterMaxSeconds, 90);
    assert.equal(cfg.seatCount, 6);
    assert.equal(cfg.timeWindowMinutes, 0);
    assert.equal(cfg.seatHoldMinutes, 1);
    assert.equal(cfg.autoRebookOnExpire, false);
    assert.equal(cfg.patternWatchEnabled, true);
    assert.equal(cfg.remoteControlEnabled, false);
    assert.equal(cfg.remotePin, "987654");
    assert.equal(cfg.ntfyTopic, "my-secret-topic");

    const cfgUpper = theatres.normalizeConfig({
      seatHoldMinutes: 120,
      autoRebookOnExpire: "false"
    });
    assert.equal(cfgUpper.seatHoldMinutes, 60);
    assert.equal(cfgUpper.autoRebookOnExpire, false);

    const cfgUndefinedRebook = theatres.normalizeConfig({
      seatHoldMinutes: "12",
      autoRebookOnExpire: undefined
    });
    assert.equal(cfgUndefinedRebook.seatHoldMinutes, 12);
    assert.equal(cfgUndefinedRebook.autoRebookOnExpire, true);

    assert.equal(theatres.sanitizeNtfyTopic("   /// !!!   "), "");
    assert.equal(theatres.sanitizeNtfyTopic("/my / topic!!"), "my-topic");

    assert.equal(theatres.DEFAULT_CONFIG.preferredRows, "H, F, I, G, E");
    assert.deepEqual(defaults.preferredRows, ["H", "F", "I", "G", "E"]);
    assert.deepEqual(theatres.normalizeConfig({ preferredRows: "h f, i  g, e, h" }).preferredRows, ["H", "F", "I", "G", "E"]);
    assert.deepEqual(theatres.normalizeConfig({ preferredRows: ["e", " g "] }).preferredRows, ["E", "G"]);
    assert.deepEqual(theatres.normalizeConfig({ preferredRows: "" }).preferredRows, []);
  });

  it("resolves target city slugs and rewrites direct movie URL for Vellore vs dual-city", () => {
    assert.deepEqual(
      theatres.getTargetCitySlugs({
        region: "Vellore",
        selectedTheatreIds: ["pvr-velocity-silk-mill"],
        customTheatreKeywords: ""
      }),
      ["vellore"]
    );
    assert.deepEqual(
      theatres.getTargetCitySlugs({
        region: "Chennai + Vellore",
        selectedTheatreIds: ["pvr-palazzo-nexus-vijaya", "galaxy-cinemas-katpadi"],
        customTheatreKeywords: ""
      }),
      ["chennai", "vellore"]
    );
    assert.equal(
      theatres.rewriteMovieUrlForCity(
        "https://www.district.in/movies/dune-part-three-movie-tickets-in-chennai-MV207332",
        "vellore"
      ),
      "https://www.district.in/movies/dune-part-three-movie-tickets-in-vellore-MV207332"
    );
  });
});

describe("matchMovieTitle", () => {
  it("matches comma-separated variants and rejects unrelated titles", () => {
    const names = "Dune: Part Three, Dune 3, Dune Messiah";
    assert.equal(matcher.matchMovieTitle("Dune: Part Three (IMAX 2D)", names), true);
    assert.equal(matcher.matchMovieTitle("Dune 3", names), true);
    assert.equal(matcher.matchMovieTitle("Dune Messiah", names), true);
    assert.equal(matcher.matchMovieTitle("Dunebuggy Racing", "Dune"), false);
    assert.equal(matcher.matchMovieTitle("Dune: Part Three (Tamil)", names, "Tamil"), false);
  });
});

describe("matchTheatre", () => {
  it("matches selected Chennai and Vellore presets strictly without cross-matching", () => {
    const opts = {
      selectedTheatreIds: ["pvr-palazzo-nexus-vijaya", "pvr-velocity-silk-mill"],
      customTheatreKeywords: ""
    };

    assert.equal(matcher.matchTheatre("PVR Palazzo, The Nexus Vijaya Mall, Vadapalani", opts), true);
    assert.equal(matcher.matchTheatre("PVR Velocity, Silk Mill, Vellore", opts), true);
    assert.equal(matcher.matchTheatre("PVR VR Mall, Anna Nagar", opts), false);
    assert.equal(matcher.matchTheatre("PVR Grand Galada, Pallavaram", opts), false);
    assert.equal(matcher.matchTheatre("INOX National, Arcot Road", opts), false);
  });

  it("matches AGS, INOX, Cinepolis, Vellore Galaxy Theatre/Multiplex, and custom keywords", () => {
    assert.equal(
      matcher.matchTheatre("AGS Cinemas OMR, Navallur", {
        selectedTheatreIds: ["ags-cinemas-chennai"],
        customTheatreKeywords: ""
      }),
      true
    );
    assert.equal(
      matcher.matchTheatre("INOX: National, Virugambakkam, Arcot Road", {
        selectedTheatreIds: ["inox-national-arcot-road"],
        customTheatreKeywords: ""
      }),
      true
    );
    assert.equal(
      matcher.matchTheatre("Cinepolis: BSR Mall, Thoraipakkam", {
        selectedTheatreIds: ["cinepolis-bsr-mall"],
        customTheatreKeywords: ""
      }),
      true
    );
    assert.equal(
      matcher.matchTheatre("Galaxy Multiplex", {
        selectedTheatreIds: ["galaxy-cinemas-katpadi"],
        customTheatreKeywords: ""
      }),
      true
    );
    assert.equal(
      matcher.matchTheatre("Rohini Silver Screens, Koyambedu", {
        selectedTheatreIds: [],
        customTheatreKeywords: "rohini, broadway"
      }),
      true
    );
  });
});

describe("matchFormat", () => {
  it("strictly validates IMAX 2D, 2D, 3D, 4DX, ICE, and Any without substring false positives", () => {
    assert.equal(matcher.matchFormat("IMAX 2D", "IMAX 2D"), true);
    assert.equal(matcher.matchFormat("IMAX 2D Price 500", "IMAX 2D"), true);
    assert.equal(matcher.matchFormat("IMAX 3D", "IMAX 2D"), false);
    assert.equal(matcher.matchFormat("2D", "IMAX 2D"), false);
    assert.equal(matcher.matchFormat("IMAX 2D", "2D"), false);
    assert.equal(matcher.matchFormat("4DX", "2D"), false);
    assert.equal(matcher.matchFormat("P[XL] 2D", "2D"), false);
    assert.equal(matcher.matchFormat("2D Dolby Atmos", "2D"), true);
    assert.equal(matcher.matchFormat("2D Price 250", "2D"), true);
    assert.equal(matcher.matchFormat("DOLBY ATMOS", "2D"), true);
    assert.equal(matcher.matchFormat("", "2D"), true);
    assert.equal(matcher.matchFormat("2D", "2D"), true);
    assert.equal(matcher.matchFormat("3D", "3D"), true);
    assert.equal(matcher.matchFormat("4DX 3D", "4DX"), true);
    assert.equal(matcher.matchFormat("4DX 2D", "4DX"), true);
    assert.equal(matcher.matchFormat("ICE", "ICE"), true);
    assert.equal(matcher.matchFormat("IMAX 2D", "Any"), true);
  });
});

describe("matchDateLabel and matchAndRankShowtimes", () => {
  it("matches target dates while ignoring clock times and verifying ISO month hints", () => {
    assert.equal(matcher.matchDateLabel("Sun 27 Dec", "27", "Dec"), true);
    assert.equal(matcher.matchDateLabel("2026-12-27", "27", "Dec"), true);
    assert.equal(matcher.matchDateLabel("2026-11-27", "27", "Dec"), false);
    assert.equal(matcher.matchDateLabel("Sun 27 Nov", "27", "Dec"), false);
    assert.equal(matcher.matchDateLabel("1:27 PM", "27", "Dec"), false);

    // Contract C4: ISO targetDate parses day=g3 and defaults monthHint=MONTHS[g2-1]
    assert.equal(matcher.matchDateLabel("Sun 27 Dec", "2026-12-27", ""), true);
    assert.equal(matcher.matchDateLabel("2026-12-27", "2026-12-27", ""), true);
    assert.equal(matcher.matchDateLabel("2026-11-27", "2026-12-27", ""), false);
    assert.equal(matcher.matchDateLabel("Sun 27 Nov", "2026-12-27", ""), false);
    assert.equal(matcher.matchDateLabel("2026-12-27", "2026-12-27", "Nov"), false);
    // Never concatenate all digits in targetDate (e.g. "27 Dec 2026" -> day 27, not 272026)
    assert.equal(matcher.matchDateLabel("Sun 27 Dec", "27 Dec 2026", ""), true);
    assert.equal(matcher.matchDateLabel("Sun 27 Nov", "27 Dec 2026", ""), false);
  });

  it("ranks exact time matches first within ± window (including 0 window) and skips sold out", () => {
    const candidates = [
      {
        dom_index: 0,
        theatre_name: "PVR Palazzo, Nexus Vijaya Mall",
        time_text: "12:55 PM",
        format_text: "IMAX 2D",
        status_text: "12:55 PM IMAX 2D",
        is_available: true
      },
      {
        dom_index: 1,
        theatre_name: "PVR Palazzo, Nexus Vijaya Mall",
        time_text: "1:05 PM",
        format_text: "IMAX 2D",
        status_text: "1:05 PM IMAX 2D Sold Out",
        is_available: true
      },
      {
        dom_index: 2,
        theatre_name: "PVR Palazzo, Nexus Vijaya Mall",
        time_text: "1:10 PM",
        format_text: "IMAX 2D",
        status_text: "1:10 PM IMAX 2D",
        is_available: true
      },
      {
        dom_index: 3,
        theatre_name: "PVR Palazzo, Nexus Vijaya Mall",
        time_text: "2:00 PM",
        format_text: "IMAX 2D",
        status_text: "2:00 PM IMAX 2D",
        is_available: true
      }
    ];

    const ranked = matcher.matchAndRankShowtimes(candidates, {
      selectedTheatreIds: ["pvr-palazzo-nexus-vijaya"],
      customTheatreKeywords: "",
      showFormat: "IMAX 2D",
      preferredTime: "1:05 PM",
      timeWindowMinutes: 15
    });

    assert.equal(ranked.length, 2);
    assert.equal(ranked[0].candidate.time_text, "1:10 PM");
    assert.equal(ranked[1].candidate.time_text, "12:55 PM");

    const exactOnly = matcher.matchAndRankShowtimes(
      [
        {
          dom_index: 4,
          theatre_name: "PVR Sathyam, Royapettah",
          time_text: "1:05 PM",
          format_text: "2D Dolby Atmos",
          status_text: "1:05 PM",
          is_available: true
        },
        {
          dom_index: 5,
          theatre_name: "PVR Sathyam, Royapettah",
          time_text: "1:10 PM",
          format_text: "2D",
          status_text: "1:10 PM",
          is_available: true
        }
      ],
      {
        selectedTheatreIds: ["pvr-sathyam-royapettah"],
        customTheatreKeywords: "",
        showFormat: "2D",
        preferredTime: "1:05 PM",
        timeWindowMinutes: 0
      }
    );
    assert.equal(exactOnly.length, 1);
    assert.equal(exactOnly[0].candidate.time_text, "1:05 PM");
  });
});
