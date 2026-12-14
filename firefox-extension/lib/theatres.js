(function (root, factory) {
  if (typeof module === "object" && module.exports) {
    module.exports = factory();
  } else {
    root.DistrictTheatres = factory();
  }
}(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  const PRESET_THEATRES = [
    // Chennai
    {
      id: "pvr-palazzo-nexus-vijaya",
      region: "Chennai",
      label: "PVR Palazzo - The Nexus Vijaya Mall",
      requiredAll: ["palazzo"],
      requiredAny: ["pvr", "nexus", "vijaya"],
      exclude: ["vr mall", "anna nagar", "grand galada"]
    },
    {
      id: "pvr-sathyam-royapettah",
      region: "Chennai",
      label: "PVR Sathyam - Royapettah",
      requiredAll: ["sathyam"],
      requiredAny: ["pvr", "royapettah", "sathyam"],
      exclude: []
    },
    {
      id: "pvr-escape-express-avenue",
      region: "Chennai",
      label: "PVR Escape - Express Avenue",
      requiredAll: ["escape"],
      requiredAny: ["pvr", "express", "avenue", "royapettah", "escape"],
      exclude: []
    },
    {
      id: "pvr-luxe-phoenix-marketcity",
      region: "Chennai",
      label: "PVR Luxe - Phoenix MarketCity",
      requiredAll: [],
      requiredAny: ["luxe", "phoenix marketcity", "phoenix market city"],
      exclude: []
    },
    {
      id: "pvr-vr-mall-anna-nagar",
      region: "Chennai",
      label: "PVR VR Mall - Anna Nagar",
      requiredAll: ["pvr"],
      requiredAny: ["vr mall", "vr chennai", "anna nagar"],
      exclude: ["palazzo", "nexus"]
    },
    {
      id: "pvr-grand-galada",
      region: "Chennai",
      label: "PVR Grand Galada",
      requiredAll: [],
      requiredAny: ["grand galada", "galada"],
      exclude: []
    },
    {
      id: "inox-national-arcot-road",
      region: "Chennai",
      label: "INOX National - Arcot Road",
      requiredAll: ["inox"],
      requiredAny: ["national", "arcot", "virugambakkam"],
      exclude: ["marina"]
    },
    {
      id: "inox-marina-mall",
      region: "Chennai",
      label: "INOX Marina Mall",
      requiredAll: ["inox"],
      requiredAny: ["marina"],
      exclude: []
    },
    {
      id: "ags-cinemas-chennai",
      region: "Chennai",
      label: "AGS Cinemas - T. Nagar / Navallur / Villivakkam",
      requiredAll: ["ags"],
      requiredAny: ["t nagar", "tnagar", "navallur", "navaloor", "villivakkam"],
      exclude: []
    },
    {
      id: "cinepolis-bsr-mall",
      region: "Chennai",
      label: "Cinepolis - BSR Mall",
      requiredAll: ["cinepolis"],
      requiredAny: ["bsr", "thoraipakkam", "omr"],
      exclude: []
    },

    // Vellore
    {
      id: "pvr-velocity-silk-mill",
      region: "Vellore",
      label: "PVR Velocity - Silk Mill",
      requiredAll: [],
      requiredAny: ["velocity", "silk mill"],
      exclude: []
    },
    {
      id: "galaxy-cinemas-katpadi",
      region: "Vellore",
      label: "Galaxy Cinemas - Katpadi",
      requiredAll: ["galaxy"],
      requiredAny: ["katpadi", "vellore", "cinemas"],
      exclude: []
    },
    {
      id: "venus-cinemas-vellore",
      region: "Vellore",
      label: "Venus Cinemas - Vellore",
      requiredAll: ["venus"],
      requiredAny: ["vellore", "cinemas", "theatre", "venus"],
      exclude: []
    },
    {
      id: "vishnu-cinemas-vellore",
      region: "Vellore",
      label: "Vishnu Cinemas - Vellore",
      requiredAll: ["vishnu"],
      requiredAny: ["vellore", "cinemas", "theatre", "vishnu"],
      exclude: []
    },
    {
      id: "apsara-theatre-vellore",
      region: "Vellore",
      label: "Apsara Theatre - Vellore",
      requiredAll: ["apsara"],
      requiredAny: ["vellore", "theatre", "cinemas", "apsara"],
      exclude: []
    }
  ];

  const DEFAULT_CONFIG = {
    movieNames: "Dune: Part Three, Dune 3, Dune Messiah, Dune",
    directMovieUrl: "https://www.district.in/movies/dune-part-three-movie-tickets-in-chennai-MV207332",
    region: "Chennai",
    selectedTheatreIds: ["pvr-palazzo-nexus-vijaya"],
    customTheatreKeywords: "",
    showFormat: "IMAX 2D",
    targetDate: "27",
    targetMonthHint: "Dec",
    preferredTime: "1:05 PM",
    timeWindowMinutes: 15,
    seatCount: 1,
    excludedTiers: ["Box", "VIP", "Recliner"],
    jitterMinSeconds: 45,
    jitterMaxSeconds: 60,
    ntfyServer: "https://ntfy.sh",
    ntfyTopic: "district-palazzo-dune3-chennai-alert"
  };

  function getTheatresByRegion(region) {
    if (region === "Chennai" || region === "Vellore") {
      return PRESET_THEATRES.filter((t) => t.region === region);
    }
    return PRESET_THEATRES.slice();
  }

  function getCitySlugForRegion(region) {
    if (region === "Vellore") return "vellore";
    if (region === "Chennai") return "chennai";
    return "chennai";
  }

  return {
    PRESET_THEATRES,
    DEFAULT_CONFIG,
    getTheatresByRegion,
    getCitySlugForRegion
  };
}));
