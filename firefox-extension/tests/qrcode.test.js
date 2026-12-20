const { describe, it } = require("node:test");
const assert = require("node:assert/strict");

const qrCode = require("../lib/qrcode.js");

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
    default: throw new Error("Unknown mask");
  }
}

function buildIsFuncMap(version, size) {
  const isFunc = Array.from({ length: size }, () => new Array(size).fill(false));
  const markFinder = (top, left) => {
    for (let dr = -1; dr <= 7; dr++) {
      for (let dc = -1; dc <= 7; dc++) {
        const r = top + dr;
        const c = left + dc;
        if (r >= 0 && r < size && c >= 0 && c < size) isFunc[r][c] = true;
      }
    }
  };
  markFinder(0, 0);
  markFinder(0, size - 7);
  markFinder(size - 7, 0);
  for (let i = 0; i < size; i++) {
    isFunc[6][i] = true;
    isFunc[i][6] = true;
  }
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
          isFunc[r + dr][c + dc] = true;
        }
      }
    }
  }
  isFunc[4 * version + 9][8] = true;
  for (let i = 0; i <= 8; i++) {
    if (i !== 6) {
      isFunc[8][i] = true;
      isFunc[i][8] = true;
    }
  }
  for (let i = 0; i < 8; i++) isFunc[8][size - 1 - i] = true;
  for (let i = 0; i < 7; i++) isFunc[size - 1 - i][8] = true;
  if (version >= 7) {
    for (let r = 0; r < 6; r++) {
      for (let c = 0; c < 3; c++) {
        isFunc[r][size - 11 + c] = true;
        isFunc[size - 11 + c][r] = true;
      }
    }
  }
  return isFunc;
}

function decodeQrMatrixForTest(qr) {
  const { version, size, modules } = qr;
  const spec = qrCode._internal.VERSION_SPECS_M.find((s) => s[0] === version);
  assert.ok(spec, `Unknown version ${version}`);
  const [, totalCodewords, ecPerBlock, g1Blocks, g1DataCw, g2Blocks, g2DataCw] = spec;

  // Read format bits from top-left copy (ISO/IEC 18004)
  let fmtBits = 0;
  for (let i = 0; i < 6; i++) fmtBits |= (modules[i][8] ? 1 : 0) << i;
  fmtBits |= (modules[7][8] ? 1 : 0) << 6;
  fmtBits |= (modules[8][8] ? 1 : 0) << 7;
  fmtBits |= (modules[8][7] ? 1 : 0) << 8;
  for (let i = 9; i < 15; i++) fmtBits |= (modules[8][14 - i] ? 1 : 0) << i;

  const unmaskedFmt = fmtBits ^ 0x5412;
  const ecLevelBits = (unmaskedFmt >>> 13) & 3;
  const maskPattern = (unmaskedFmt >>> 10) & 7;
  assert.equal(ecLevelBits, 0); // Level M = 00
  const expectedFmt = qrCode._internal.computeFormatBitsLevelM(maskPattern);
  assert.equal(fmtBits, expectedFmt);
  // Explicit ISO/IEC 18004 bit placement: bit 0 at (0,8) & (8,size-1), bit 14 at (8,0) & (size-1,8)
  const bit0 = (expectedFmt & 1) !== 0;
  const bit14 = ((expectedFmt >>> 14) & 1) !== 0;
  assert.equal(modules[0][8], bit0);
  assert.equal(modules[8][size - 1], bit0);
  assert.equal(modules[8][0], bit14);
  assert.equal(modules[size - 1][8], bit14);

  // Unmask & read codewords in zig-zag
  const isFunc = buildIsFuncMap(version, size);
  const allBits = [];
  for (let right = size - 1; right >= 1; right -= 2) {
    if (right === 6) right = 5;
    for (let vert = 0; vert < size; vert++) {
      for (let j = 0; j < 2; j++) {
        const x = right - j;
        const upward = ((right + 1) & 2) === 0;
        const y = upward ? size - 1 - vert : vert;
        if (!isFunc[y][x]) {
          const val = modules[y][x] !== maskBit(maskPattern, y, x);
          allBits.push(val ? 1 : 0);
        }
      }
    }
  }

  const rawCodewords = new Uint8Array(totalCodewords);
  for (let i = 0; i < totalCodewords; i++) {
    let b = 0;
    for (let k = 0; k < 8; k++) b = (b << 1) | allBits[i * 8 + k];
    rawCodewords[i] = b;
  }

  // De-interleave blocks & verify Reed-Solomon parity matches!
  const totalBlocks = g1Blocks + g2Blocks;
  const dataBlocks = [];
  for (let b = 0; b < g1Blocks; b++) dataBlocks.push(new Uint8Array(g1DataCw));
  for (let b = 0; b < g2Blocks; b++) dataBlocks.push(new Uint8Array(g2DataCw));

  let cwIdx = 0;
  const maxDataLen = Math.max(g1DataCw, g2DataCw);
  for (let col = 0; col < maxDataLen; col++) {
    for (let b = 0; b < totalBlocks; b++) {
      if (col < dataBlocks[b].length) {
        dataBlocks[b][col] = rawCodewords[cwIdx++];
      }
    }
  }
  const ecBlocks = Array.from({ length: totalBlocks }, () => new Uint8Array(ecPerBlock));
  for (let col = 0; col < ecPerBlock; col++) {
    for (let b = 0; b < totalBlocks; b++) {
      ecBlocks[b][col] = rawCodewords[cwIdx++];
    }
  }
  for (let b = 0; b < totalBlocks; b++) {
    const expectedEc = qrCode._internal.rsRemainder(dataBlocks[b], ecPerBlock);
    assert.deepEqual(ecBlocks[b], expectedEc, `RS ECC mismatch in block ${b}`);
  }

  // Concatenate data bits & parse Byte mode header
  const dataBytes = new Uint8Array(g1Blocks * g1DataCw + g2Blocks * g2DataCw);
  let pos = 0;
  for (const blk of dataBlocks) {
    dataBytes.set(blk, pos);
    pos += blk.length;
  }
  const dataBits = [];
  for (const byteVal of dataBytes) {
    for (let k = 7; k >= 0; k--) dataBits.push((byteVal >>> k) & 1);
  }
  let bitPos = 0;
  const readBits = (w) => {
    let out = 0;
    for (let i = 0; i < w; i++) out = (out << 1) | dataBits[bitPos++];
    return out;
  };
  assert.equal(readBits(4), 0b0100); // Byte mode
  const byteLen = readBits(version <= 9 ? 8 : 16);
  const decodedBytes = new Uint8Array(byteLen);
  for (let i = 0; i < byteLen; i++) decodedBytes[i] = readBits(8);
  return new TextDecoder("utf-8", { fatal: true }).decode(decodedBytes);
}

describe("Zero-dependency local QR generator (lib/qrcode.js)", () => {
  it("generates spec-compliant QR matrices across pairing payloads (V1-V14) that decode cleanly", () => {
    const samples = [
      "hello",
      JSON.stringify({
        v: 2,
        topic: "district-palazzo-dune3-chennai-alert",
        key: "dtk_0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
      }),
      JSON.stringify({
        v: 2,
        topic: "custom-very-long-topic-name-for-higher-version-qr-code-testing-1234567890",
        key: "dtk_fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210",
        server: "https://ntfy.example.org"
      })
    ];

    for (const payload of samples) {
      const qr = qrCode.generateMatrix(payload);
      assert.equal(qr.size, 21 + 4 * (qr.version - 1));
      assert.equal(qr.modules.length, qr.size);
      // Dark module at (4*V + 9, 8)
      assert.equal(qr.modules[4 * qr.version + 9][8], true);
      // Finder centers at (3,3), (3, size-4), (size-4, 3)
      assert.equal(qr.modules[3][3], true);
      assert.equal(qr.modules[3][qr.size - 4], true);
      assert.equal(qr.modules[qr.size - 4][3], true);

      const decoded = decodeQrMatrixForTest(qr);
      assert.equal(decoded, payload);
    }
  });

  it("renders to a canvas with quiet zone and wipes canvas cleanly on clearCanvas", () => {
    const rects = [];
    let cleared = false;
    const fakeCanvas = {
      width: 0,
      height: 0,
      getContext(kind) {
        assert.equal(kind, "2d");
        return {
          fillStyle: "",
          fillRect(x, y, w, h) {
            rects.push({ style: this.fillStyle, x, y, w, h });
          },
          clearRect() {
            cleared = true;
          }
        };
      }
    };

    const qr = qrCode.renderToCanvas(fakeCanvas, '{"v":2,"topic":"abc","key":"dtk_' + "ab".repeat(32) + '"}', {
      moduleSize: 4,
      quietZone: 4
    });
    const expectedPx = (qr.size + 8) * 4;
    assert.equal(fakeCanvas.width, expectedPx);
    assert.equal(fakeCanvas.height, expectedPx);
    assert.equal(rects[0].style, "#FFFFFF");
    assert.equal(rects[0].w, expectedPx);
    assert.ok(rects.length > 50);

    qrCode.clearCanvas(fakeCanvas);
    assert.equal(cleared, true);
    assert.equal(fakeCanvas.width, 0);
    assert.equal(fakeCanvas.height, 0);
  });

  it("places timing-row/col alignment patterns intact on Version 7+ pairing payloads and round-trips JSON", () => {
    const payload = JSON.stringify({
      v: 2,
      topic: "district-palazzo-dune3-chennai-alert",
      key: "dtk_" + "a1".repeat(32),
      server: "https://ntfy.sh"
    });
    const qr = qrCode.generateMatrix(payload);
    assert.ok(qr.version >= 7, `Expected Version 7+, got V${qr.version}`);

    const coords = ALIGNMENT_COORDS[qr.version];
    assert.ok(coords.length >= 3);
    const mid = coords[1];
    // Verify both middle alignment patterns centered on timing row 6 and timing col 6
    for (const [r, c] of [[6, mid], [mid, 6]]) {
      assert.equal(qr.modules[r][c], true);
      for (let dr = -2; dr <= 2; dr++) {
        for (let dc = -2; dc <= 2; dc++) {
          const expectedDark = Math.max(Math.abs(dr), Math.abs(dc)) !== 1;
          assert.equal(
            qr.modules[r + dr][c + dc],
            expectedDark,
            `Alignment ring mismatch at (${r + dr}, ${c + dc}) for center (${r}, ${c})`
          );
        }
      }
    }

    assert.equal(decodeQrMatrixForTest(qr), payload);
  });
});
