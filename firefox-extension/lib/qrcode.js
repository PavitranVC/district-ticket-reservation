(function (root, factory) {
  if (typeof module === "object" && module.exports) {
    module.exports = factory();
  } else {
    root.DistrictQrCode = factory();
  }
}(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  // ISO/IEC 18004 QR Code Generator (Byte mode, Error Correction Level M, Versions 1-14)
  // Pure JS, zero dependencies, zero external network requests.

  const ALIGNMENT_COORDS = {
    1: [],
    2: [6, 18],
    3: [6, 22],
    4: [6, 26],
    5: [6, 30],
    6: [6, 34],
    7: [6, 22, 38],
    8: [6, 24, 42],
    9: [6, 26, 46],
    10: [6, 28, 50],
    11: [6, 30, 54],
    12: [6, 32, 58],
    13: [6, 34, 62],
    14: [6, 26, 46, 66]
  };

  // [version, totalCodewords, ecPerBlock, g1Blocks, g1DataCw, g2Blocks, g2DataCw] for ECC Level M
  const VERSION_SPECS_M = [
    [1, 26, 10, 1, 16, 0, 0],
    [2, 44, 16, 1, 28, 0, 0],
    [3, 70, 26, 1, 44, 0, 0],
    [4, 100, 18, 2, 32, 0, 0],
    [5, 134, 24, 2, 43, 0, 0],
    [6, 172, 16, 4, 27, 0, 0],
    [7, 196, 18, 4, 31, 0, 0],
    [8, 242, 22, 2, 38, 2, 39],
    [9, 292, 22, 3, 36, 2, 37],
    [10, 346, 26, 4, 43, 1, 44],
    [11, 404, 30, 1, 50, 4, 51],
    [12, 466, 22, 6, 36, 2, 37],
    [13, 532, 22, 8, 37, 1, 38],
    [14, 581, 24, 4, 40, 5, 41]
  ];

  // GF(256) with primitive polynomial 0x11D
  const GF_EXP = new Uint8Array(512);
  const GF_LOG = new Uint8Array(256);
  (function initGaloisField() {
    let x = 1;
    for (let i = 0; i < 255; i++) {
      GF_EXP[i] = x;
      GF_LOG[x] = i;
      x <<= 1;
      if (x & 0x100) {
        x ^= 0x11d;
      }
    }
    for (let i = 255; i < 512; i++) {
      GF_EXP[i] = GF_EXP[i - 255];
    }
  }());

  function gfMul(a, b) {
    if (a === 0 || b === 0) return 0;
    return GF_EXP[GF_LOG[a] + GF_LOG[b]];
  }

  function rsGeneratorPoly(degree) {
    let poly = new Uint8Array([1]);
    for (let i = 0; i < degree; i++) {
      const next = new Uint8Array(poly.length + 1);
      const root = GF_EXP[i];
      for (let j = 0; j < poly.length; j++) {
        next[j] ^= poly[j];
        next[j + 1] ^= gfMul(poly[j], root);
      }
      poly = next;
    }
    return poly;
  }

  function rsRemainder(dataBytes, ecCount) {
    const gen = rsGeneratorPoly(ecCount);
    const rem = new Uint8Array(ecCount);
    for (let i = 0; i < dataBytes.length; i++) {
      const factor = dataBytes[i] ^ rem[0];
      for (let j = 0; j < ecCount - 1; j++) {
        rem[j] = rem[j + 1];
      }
      rem[ecCount - 1] = 0;
      if (factor !== 0) {
        for (let j = 0; j < ecCount; j++) {
          rem[j] ^= gfMul(gen[j + 1], factor);
        }
      }
    }
    return rem;
  }

  function encodeUtf8Bytes(text) {
    return new TextEncoder().encode(String(text ?? ""));
  }

  function selectVersionSpec(byteLength) {
    for (const spec of VERSION_SPECS_M) {
      const version = spec[0];
      const totalDataCw = spec[3] * spec[4] + spec[5] * spec[6];
      const headerBits = version <= 9 ? 4 + 8 : 4 + 16;
      const capacityBits = totalDataCw * 8;
      const neededBits = headerBits + byteLength * 8;
      if (neededBits <= capacityBits) {
        return spec;
      }
    }
    throw new Error(`QR payload too long (${byteLength} bytes; max 362 bytes).`);
  }

  function buildDataCodewords(bytes, spec) {
    const version = spec[0];
    const totalDataCw = spec[3] * spec[4] + spec[5] * spec[6];
    const bitBuffer = [];

    function pushBits(value, width) {
      for (let i = width - 1; i >= 0; i--) {
        bitBuffer.push((value >>> i) & 1);
      }
    }

    // Mode 0100 (Byte)
    pushBits(0b0100, 4);
    const ccWidth = version <= 9 ? 8 : 16;
    pushBits(bytes.length, ccWidth);
    for (let i = 0; i < bytes.length; i++) {
      pushBits(bytes[i], 8);
    }

    const capacityBits = totalDataCw * 8;
    const terminatorBits = Math.min(4, capacityBits - bitBuffer.length);
    for (let i = 0; i < terminatorBits; i++) {
      bitBuffer.push(0);
    }
    while (bitBuffer.length % 8 !== 0) {
      bitBuffer.push(0);
    }

    const codewords = new Uint8Array(totalDataCw);
    let idx = 0;
    for (let i = 0; i < bitBuffer.length; i += 8) {
      let byteVal = 0;
      for (let b = 0; b < 8; b++) {
        byteVal = (byteVal << 1) | bitBuffer[i + b];
      }
      codewords[idx++] = byteVal;
    }

    const padBytes = [0xec, 0x11];
    let padIdx = 0;
    while (idx < totalDataCw) {
      codewords[idx++] = padBytes[padIdx];
      padIdx ^= 1;
    }
    return codewords;
  }

  function interleaveCodewords(dataCodewords, spec) {
    const [, totalCodewords, ecPerBlock, g1Blocks, g1DataCw, g2Blocks, g2DataCw] = spec;
    const dataBlocks = [];
    const ecBlocks = [];
    let offset = 0;

    for (let i = 0; i < g1Blocks; i++) {
      const block = dataCodewords.slice(offset, offset + g1DataCw);
      offset += g1DataCw;
      dataBlocks.push(block);
      ecBlocks.push(rsRemainder(block, ecPerBlock));
    }
    for (let i = 0; i < g2Blocks; i++) {
      const block = dataCodewords.slice(offset, offset + g2DataCw);
      offset += g2DataCw;
      dataBlocks.push(block);
      ecBlocks.push(rsRemainder(block, ecPerBlock));
    }

    const out = new Uint8Array(totalCodewords);
    let outIdx = 0;
    const maxDataLen = Math.max(g1DataCw, g2DataCw);
    for (let col = 0; col < maxDataLen; col++) {
      for (let b = 0; b < dataBlocks.length; b++) {
        if (col < dataBlocks[b].length) {
          out[outIdx++] = dataBlocks[b][col];
        }
      }
    }
    for (let col = 0; col < ecPerBlock; col++) {
      for (let b = 0; b < ecBlocks.length; b++) {
        out[outIdx++] = ecBlocks[b][col];
      }
    }
    return out;
  }

  function createFunctionMatrix(version) {
    const size = 21 + 4 * (version - 1);
    const modules = Array.from({ length: size }, () => new Array(size).fill(false));
    const isFunc = Array.from({ length: size }, () => new Array(size).fill(false));

    function setFuncModule(r, c, dark) {
      if (r < 0 || r >= size || c < 0 || c >= size) return;
      modules[r][c] = Boolean(dark);
      isFunc[r][c] = true;
    }

    function drawFinder(top, left) {
      for (let dr = -1; dr <= 7; dr++) {
        for (let dc = -1; dc <= 7; dc++) {
          const r = top + dr;
          const c = left + dc;
          if (r < 0 || r >= size || c < 0 || c >= size) continue;
          const inBox = dr >= 0 && dr <= 6 && dc >= 0 && dc <= 6;
          const dark = inBox && (
            dr === 0 || dr === 6 || dc === 0 || dc === 6 ||
            (dr >= 2 && dr <= 4 && dc >= 2 && dc <= 4)
          );
          setFuncModule(r, c, dark);
        }
      }
    }

    drawFinder(0, 0);
    drawFinder(0, size - 7);
    drawFinder(size - 7, 0);

    // Timing patterns
    for (let i = 0; i < size; i++) {
      if (!isFunc[6][i]) setFuncModule(6, i, i % 2 === 0);
      if (!isFunc[i][6]) setFuncModule(i, 6, i % 2 === 0);
    }

    // Alignment patterns
    const coords = ALIGNMENT_COORDS[version] || [];
    const lastIdx = coords.length - 1;
    for (let ri = 0; ri < coords.length; ri++) {
      for (let ci = 0; ci < coords.length; ci++) {
        if ((ri === 0 && ci === 0) || (ri === 0 && ci === lastIdx) || (ri === lastIdx && ci === 0)) {
          continue;
        }
        const r = coords[ri];
        const c = coords[ci];
        for (let dr = -2; dr <= 2; dr++) {
          for (let dc = -2; dc <= 2; dc++) {
            const dark = Math.max(Math.abs(dr), Math.abs(dc)) !== 1;
            setFuncModule(r + dr, c + dc, dark);
          }
        }
      }
    }

    // Dark module
    setFuncModule(4 * version + 9, 8, true);

    // Reserve format info areas
    for (let i = 0; i <= 8; i++) {
      if (i !== 6) {
        isFunc[8][i] = true;
        isFunc[i][8] = true;
      }
    }
    for (let i = 0; i < 8; i++) {
      isFunc[8][size - 1 - i] = true;
    }
    for (let i = 0; i < 7; i++) {
      isFunc[size - 1 - i][8] = true;
    }

    // Version info for V >= 7
    if (version >= 7) {
      let rem = version;
      for (let i = 0; i < 12; i++) {
        rem = (rem << 1) ^ ((rem >>> 11) * 0x1f25);
      }
      const bits = (version << 12) | rem;
      for (let i = 0; i < 18; i++) {
        const dark = ((bits >>> i) & 1) !== 0;
        const a = size - 11 + (i % 3);
        const b = Math.floor(i / 3);
        setFuncModule(b, a, dark);
        setFuncModule(a, b, dark);
      }
    }

    return { size, modules, isFunc };
  }

  function placeCodewords(modules, isFunc, size, codewords) {
    let bitIdx = 0;
    const totalBits = codewords.length * 8;

    for (let right = size - 1; right >= 1; right -= 2) {
      if (right === 6) right = 5;
      for (let vert = 0; vert < size; vert++) {
        for (let j = 0; j < 2; j++) {
          const x = right - j;
          const upward = ((right + 1) & 2) === 0;
          const y = upward ? size - 1 - vert : vert;
          if (!isFunc[y][x] && bitIdx < totalBits) {
            const byteVal = codewords[bitIdx >>> 3];
            const bit = (byteVal >>> (7 - (bitIdx & 7))) & 1;
            modules[y][x] = bit !== 0;
            bitIdx++;
          }
        }
      }
    }
  }

  function computeFormatBitsLevelM(maskPattern) {
    // Level M = 00 (2 bits) + 3-bit maskPattern
    const data = (0b00 << 3) | (maskPattern & 7);
    let rem = data;
    for (let i = 0; i < 10; i++) {
      rem = (rem << 1) ^ ((rem >>> 9) * 0x537);
    }
    return ((data << 10) | rem) ^ 0x5412;
  }

  function writeFormatInfo(modules, size, maskPattern) {
    const bits = computeFormatBitsLevelM(maskPattern);
    for (let i = 0; i < 6; i++) {
      modules[i][8] = ((bits >>> i) & 1) !== 0;
    }
    modules[7][8] = ((bits >>> 6) & 1) !== 0;
    modules[8][8] = ((bits >>> 7) & 1) !== 0;
    modules[8][7] = ((bits >>> 8) & 1) !== 0;
    for (let i = 9; i < 15; i++) {
      modules[8][14 - i] = ((bits >>> i) & 1) !== 0;
    }
    for (let i = 0; i < 8; i++) {
      modules[8][size - 1 - i] = ((bits >>> i) & 1) !== 0;
    }
    for (let i = 8; i < 15; i++) {
      modules[size - 15 + i][8] = ((bits >>> i) & 1) !== 0;
    }
  }

  function maskBit(maskPattern, r, c) {
    switch (maskPattern) {
      case 0: return (r + c) % 2 === 0;
      case 1: return r % 2 === 0;
      case 2: return c % 3 === 0;
      case 3: return (r + c) % 3 === 0;
      case 4: return (Math.floor(r / 2) + Math.floor(c / 3)) % 2 === 0;
      case 5: return ((r * c) % 2) + ((r * c) % 3) === 0;
      case 6: return (((r * c) % 2) + ((r * c) % 3)) % 2 === 0;
      case 7: return (((r + c) % 2) + ((r * c) % 3)) % 2 === 0;
      default: return false;
    }
  }

  function applyMaskCopy(baseModules, isFunc, size, maskPattern) {
    const out = Array.from({ length: size }, (_, r) => {
      const row = baseModules[r].slice();
      for (let c = 0; c < size; c++) {
        if (!isFunc[r][c] && maskBit(maskPattern, r, c)) {
          row[c] = !row[c];
        }
      }
      return row;
    });
    writeFormatInfo(out, size, maskPattern);
    return out;
  }

  function computePenalty(modules, size) {
    let penalty = 0;

    // Rule 1: 5+ consecutive same-color modules in rows/cols
    for (let r = 0; r < size; r++) {
      let runColor = modules[r][0];
      let runLen = 1;
      for (let c = 1; c < size; c++) {
        if (modules[r][c] === runColor) {
          runLen++;
        } else {
          if (runLen >= 5) penalty += 3 + (runLen - 5);
          runColor = modules[r][c];
          runLen = 1;
        }
      }
      if (runLen >= 5) penalty += 3 + (runLen - 5);
    }
    for (let c = 0; c < size; c++) {
      let runColor = modules[0][c];
      let runLen = 1;
      for (let r = 1; r < size; r++) {
        if (modules[r][c] === runColor) {
          runLen++;
        } else {
          if (runLen >= 5) penalty += 3 + (runLen - 5);
          runColor = modules[r][c];
          runLen = 1;
        }
      }
      if (runLen >= 5) penalty += 3 + (runLen - 5);
    }

    // Rule 2: 2x2 blocks of same color
    for (let r = 0; r < size - 1; r++) {
      for (let c = 0; c < size - 1; c++) {
        const color = modules[r][c];
        if (
          modules[r][c + 1] === color &&
          modules[r + 1][c] === color &&
          modules[r + 1][c + 1] === color
        ) {
          penalty += 3;
        }
      }
    }

    // Rule 3: finder-like 1:1:3:1:1 patterns
    function matchesFinderPattern(arr, idx) {
      if (idx + 10 < arr.length) {
        if (
          arr[idx] && !arr[idx + 1] && arr[idx + 2] && arr[idx + 3] && arr[idx + 4] &&
          !arr[idx + 5] && arr[idx + 6] && !arr[idx + 7] && !arr[idx + 8] && !arr[idx + 9] && !arr[idx + 10]
        ) return true;
        if (
          !arr[idx] && !arr[idx + 1] && !arr[idx + 2] && !arr[idx + 3] && arr[idx + 4] &&
          !arr[idx + 5] && arr[idx + 6] && arr[idx + 7] && arr[idx + 8] && !arr[idx + 9] && arr[idx + 10]
        ) return true;
      }
      return false;
    }

    for (let r = 0; r < size; r++) {
      for (let c = 0; c <= size - 11; c++) {
        if (matchesFinderPattern(modules[r], c)) penalty += 40;
      }
    }
    const colArr = new Array(size);
    for (let c = 0; c < size; c++) {
      for (let r = 0; r < size; r++) colArr[r] = modules[r][c];
      for (let r = 0; r <= size - 11; r++) {
        if (matchesFinderPattern(colArr, r)) penalty += 40;
      }
    }

    // Rule 4: dark module ratio balance
    let darkCount = 0;
    for (let r = 0; r < size; r++) {
      for (let c = 0; c < size; c++) {
        if (modules[r][c]) darkCount++;
      }
    }
    const total = size * size;
    const k = Math.floor(Math.abs(darkCount * 20 - total * 10) / total);
    penalty += k * 10;

    return penalty;
  }

  function generateMatrix(text) {
    const utf8Bytes = encodeUtf8Bytes(text);
    const spec = selectVersionSpec(utf8Bytes.length);
    const version = spec[0];
    const dataCw = buildDataCodewords(utf8Bytes, spec);
    const finalCw = interleaveCodewords(dataCw, spec);
    const { size, modules, isFunc } = createFunctionMatrix(version);
    placeCodewords(modules, isFunc, size, finalCw);

    let bestMask = 0;
    let bestModules = null;
    let bestPenalty = Infinity;
    for (let mask = 0; mask < 8; mask++) {
      const candidate = applyMaskCopy(modules, isFunc, size, mask);
      const pen = computePenalty(candidate, size);
      if (pen < bestPenalty) {
        bestPenalty = pen;
        bestMask = mask;
        bestModules = candidate;
      }
    }

    return {
      version,
      size,
      maskPattern: bestMask,
      modules: bestModules
    };
  }

  function renderToCanvas(canvas, text, {
    moduleSize = 4,
    quietZone = 4,
    darkColor = "#000000",
    lightColor = "#FFFFFF"
  } = {}) {
    if (!canvas || typeof canvas.getContext !== "function") {
      throw new Error("Canvas element unavailable.");
    }
    const qr = generateMatrix(text);
    const pxSize = Math.max(2, Math.trunc(moduleSize));
    const qz = Math.max(2, Math.trunc(quietZone));
    const totalPx = (qr.size + qz * 2) * pxSize;

    canvas.width = totalPx;
    canvas.height = totalPx;
    const ctx = canvas.getContext("2d");
    ctx.fillStyle = lightColor;
    ctx.fillRect(0, 0, totalPx, totalPx);

    ctx.fillStyle = darkColor;
    for (let r = 0; r < qr.size; r++) {
      for (let c = 0; c < qr.size; c++) {
        if (qr.modules[r][c]) {
          ctx.fillRect((c + qz) * pxSize, (r + qz) * pxSize, pxSize, pxSize);
        }
      }
    }
    return qr;
  }

  function clearCanvas(canvas) {
    if (!canvas) return;
    try {
      if (typeof canvas.getContext === "function") {
        const ctx = canvas.getContext("2d");
        if (ctx && canvas.width > 0 && canvas.height > 0) {
          ctx.clearRect(0, 0, canvas.width, canvas.height);
        }
      }
      canvas.width = 0;
      canvas.height = 0;
    } catch (_) {
      // Ignore canvas clear errors on teardown
    }
  }

  return {
    generateMatrix,
    renderToCanvas,
    clearCanvas,
    _internal: {
      VERSION_SPECS_M,
      rsRemainder,
      computeFormatBitsLevelM
    }
  };
}));
