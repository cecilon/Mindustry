import { existsSync, readFileSync, writeFileSync } from "fs";
import path from "path";
import zlib from "zlib";
import { fileURLToPath } from "url";
import { spawnSync } from "child_process";

const __dirname = path.dirname(fileURLToPath(import.meta.url));

const args = process.argv.slice(2);
if (args.length < 2) {
    console.error("Usage : node write_msch.mjs <tiles.json> <sortie.msch> [msch_patch.json]");
    process.exit(1);
}

const tilesPath = path.resolve(args[0]);
const mschPath  = path.resolve(args[1]);
const patchPath = args[2]
    ? path.resolve(args[2])
    : path.join(path.dirname(tilesPath), "msch_patch.json");

if (!existsSync(tilesPath)) {
    console.error("tiles.json introuvable : " + tilesPath);
    process.exit(1);
}

const cliPath = path.join(
    process.env.APPDATA || "/usr/lib",
    "npm", "node_modules", "msch-generate", "build", "cli.js"
);

if (!existsSync(cliPath)) {
    console.error("cli.js introuvable : " + cliPath);
    process.exit(1);
}

// 1. Génération du .msch de base via msch-generate
const result = spawnSync(process.execPath, [
    cliPath,
    "build",
    "--output", mschPath,
    "--no-show",
    tilesPath
], { encoding: "utf-8" });

const out = ((result.stdout || "") + (result.stderr || "")).trim();
if (out) console.log(out);

if (result.status !== 0) {
    console.error("Erreur génération .msch (code " + result.status + ")");
    process.exit(1);
}

if (!existsSync(mschPath)) {
    console.error("Fichier .msch non créé : " + mschPath);
    process.exit(1);
}

// ============================================================================
// 2. Helpers binaires Mindustry .msch v1 (TypeIO + LogicBlock.compress)
// ============================================================================

function readUTF(buf, offset) {
    const len = buf.readUInt16BE(offset);
    const value = buf.subarray(offset + 2, offset + 2 + len).toString("utf8");
    return { value, offset: offset + 2 + len };
}

function writeUTF(str) {
    const bytes = Buffer.from(str, "utf8");
    const hdr = Buffer.alloc(2);
    hdr.writeUInt16BE(bytes.length, 0);
    return Buffer.concat([hdr, bytes]);
}

function skipTypeIO(buf, offset) {
    const type = buf.readUInt8(offset);
    offset += 1;
    switch (type) {
        case 0:  return offset; // null
        case 1:  return offset + 4; // int
        case 2:  return offset + 8; // long
        case 3:  return offset + 4; // float
        case 4: { // String
            const exists = buf.readUInt8(offset);
            offset += 1;
            if (exists !== 0) {
                const len = buf.readUInt16BE(offset);
                offset += 2 + len;
            }
            return offset;
        }
        case 5:  return offset + 3; // Content (byte type + short id)
        case 6: { // IntSeq
            const len = buf.readInt16BE(offset);
            return offset + 2 + len * 4;
        }
        case 7:  return offset + 8; // Point2 (int x + int y)
        case 8: { // Point2[]
            const len = buf.readUInt8(offset);
            return offset + 1 + len * 4;
        }
        case 9:  return offset + 3; // TechNode
        case 10: return offset + 1; // Boolean
        case 11: return offset + 8; // Double
        case 12: return offset + 4; // Building pos
        case 13: return offset + 2; // LAccess
        case 14: { // byte[] (LogicBlock compressed payload)
            const len = buf.readInt32BE(offset);
            return offset + 4 + len;
        }
        case 15: return offset + 1; // UnitCommand legacy
        case 16: { // boolean[]
            const len = buf.readInt32BE(offset);
            return offset + 4 + len;
        }
        case 17: return offset + 4; // Unit
        case 18: { // Vec2[]
            const len = buf.readInt16BE(offset);
            return offset + 2 + len * 8;
        }
        case 19: return offset + 8; // Vec2
        case 20: return offset + 1; // Team
        case 21: { // int[]
            const len = buf.readInt16BE(offset);
            return offset + 2 + len * 4;
        }
        case 22: { // Object[]
            const len = buf.readInt32BE(offset);
            offset += 4;
            for (let i = 0; i < len; i++) {
                offset = skipTypeIO(buf, offset);
            }
            return offset;
        }
        case 23: return offset + 2; // UnitCommand v7
        default:
            throw new Error(`TypeIO non supporté (id=${type}) à l'offset ${offset - 1}`);
    }
}

function encodeTypeIOPoint2(dx, dy) {
    const b = Buffer.alloc(9);
    b.writeUInt8(7, 0);
    b.writeInt32BE(dx, 1);
    b.writeInt32BE(dy, 5);
    return b;
}

function encodeLogicBlockConfig(mlog, links) {
    const codeBytes = Buffer.from(mlog, "utf8");
    const parts = [];

    const hdr = Buffer.alloc(5);
    hdr.writeUInt8(1, 0); // LogicBlock compression version = 1
    hdr.writeInt32BE(codeBytes.length, 1);
    parts.push(hdr, codeBytes);

    const cntBuf = Buffer.alloc(4);
    cntBuf.writeInt32BE(links.length, 0);
    parts.push(cntBuf);

    for (const lk of links) {
        parts.push(writeUTF(String(lk.name)));
        const xyBuf = Buffer.alloc(4);
        xyBuf.writeInt16BE(lk.dx, 0);
        xyBuf.writeInt16BE(lk.dy, 2);
        parts.push(xyBuf);
    }

    const uncompressed = Buffer.concat(parts);
    const compressed = zlib.deflateSync(uncompressed);

    const typeHdr = Buffer.alloc(5);
    typeHdr.writeUInt8(14, 0); // TypeIO byte[]
    typeHdr.writeInt32BE(compressed.length, 1);
    return Buffer.concat([typeHdr, compressed]);
}

function decodeLogicBlockConfig(configRaw) {
    if (configRaw.length < 5 || configRaw.readUInt8(0) !== 14) {
        throw new Error("Config processeur invalide (TypeIO != 14)");
    }
    const compLen = configRaw.readInt32BE(1);
    const raw = zlib.inflateSync(configRaw.subarray(5, 5 + compLen));
    let off = 0;
    const version = raw.readUInt8(off);
    off += 1;
    const codeLen = raw.readInt32BE(off);
    off += 4;
    const code = raw.subarray(off, off + codeLen).toString("utf8");
    off += codeLen;
    const linkCount = raw.readInt32BE(off);
    off += 4;
    const links = [];
    for (let i = 0; i < linkCount; i++) {
        const nm = readUTF(raw, off);
        off = nm.offset;
        const dx = raw.readInt16BE(off);
        const dy = raw.readInt16BE(off + 2);
        off += 4;
        links.push({ name: nm.value, dx, dy });
    }
    return { version, code, links };
}

function parseMsch(fileBuf) {
    if (fileBuf.length < 6 || fileBuf.subarray(0, 4).toString("ascii") !== "msch") {
        throw new Error("En-tête .msch invalide");
    }
    const version = fileBuf.readUInt8(4);
    const data = zlib.inflateSync(fileBuf.subarray(5));
    let off = 0;

    const width = data.readUInt16BE(off); off += 2;
    const height = data.readUInt16BE(off); off += 2;

    const tagsCount = data.readUInt8(off); off += 1;
    const tags = [];
    for (let i = 0; i < tagsCount; i++) {
        const k = readUTF(data, off); off = k.offset;
        const v = readUTF(data, off); off = v.offset;
        tags.push([k.value, v.value]);
    }

    const blocksCount = data.readUInt8(off); off += 1;
    const blocks = [];
    for (let i = 0; i < blocksCount; i++) {
        const b = readUTF(data, off); off = b.offset;
        blocks.push(b.value);
    }

    const tilesCount = data.readInt32BE(off); off += 4;
    const tiles = [];
    for (let i = 0; i < tilesCount; i++) {
        const blockIdx = data.readUInt8(off); off += 1;
        const x = data.readInt16BE(off); off += 2;
        const y = data.readInt16BE(off); off += 2;
        const cfgStart = off;
        const cfgEnd = skipTypeIO(data, off);
        const configRaw = Buffer.from(data.subarray(cfgStart, cfgEnd));
        off = cfgEnd;
        const rotation = data.readUInt8(off); off += 1;
        tiles.push({ blockIdx, blockName: blocks[blockIdx], x, y, configRaw, rotation });
    }

    return { version, width, height, tags, blocks, tiles };
}

function serializeMsch(sch) {
    const parts = [];
    const dimBuf = Buffer.alloc(5);
    dimBuf.writeUInt16BE(sch.width, 0);
    dimBuf.writeUInt16BE(sch.height, 2);
    dimBuf.writeUInt8(sch.tags.length, 4);
    parts.push(dimBuf);

    for (const [k, v] of sch.tags) {
        parts.push(writeUTF(k), writeUTF(v));
    }

    const blkCntBuf = Buffer.alloc(1);
    blkCntBuf.writeUInt8(sch.blocks.length, 0);
    parts.push(blkCntBuf);
    for (const b of sch.blocks) {
        parts.push(writeUTF(b));
    }

    const tileCntBuf = Buffer.alloc(4);
    tileCntBuf.writeInt32BE(sch.tiles.length, 0);
    parts.push(tileCntBuf);

    for (const t of sch.tiles) {
        const hdr = Buffer.alloc(5);
        hdr.writeUInt8(t.blockIdx, 0);
        hdr.writeInt16BE(t.x, 1);
        hdr.writeInt16BE(t.y, 3);
        const rot = Buffer.alloc(1);
        rot.writeUInt8(t.rotation, 0);
        parts.push(hdr, t.configRaw, rot);
    }

    const deflated = zlib.deflateSync(Buffer.concat(parts));
    const magic = Buffer.from([0x6d, 0x73, 0x63, 0x68, sch.version]);
    return Buffer.concat([magic, deflated]);
}

// ============================================================================
// 3. Injection binaire des liens Mass Drivers / Ponts + Processeurs (.mlog)
// ============================================================================

if (existsSync(patchPath)) {
    const patch = JSON.parse(readFileSync(patchPath, "utf-8"));
    const p2List = patch.point2_patches || [];
    const procList = patch.processor_patches || [];

    if (p2List.length > 0 || procList.length > 0) {
        const sch = parseMsch(readFileSync(mschPath));

        const tileMap = new Map();
        for (const t of sch.tiles) {
            tileMap.set(`${t.x},${t.y}`, t);
        }

        let nbMdPatched = 0;
        let nbBrPatched = 0;
        let nbProcPatched = 0;

        for (const p2 of p2List) {
            const tile = tileMap.get(`${p2.tile_x},${p2.tile_y}`);
            if (!tile) {
                console.warn(`[PATCH] Tuile introuvable pour ${p2.block} @ (${p2.tile_x},${p2.tile_y})`);
                continue;
            }
            if (p2.block && tile.blockName !== p2.block) {
                console.warn(`[PATCH] Bloc différent en (${p2.tile_x},${p2.tile_y}): attendu ${p2.block}, trouvé ${tile.blockName}`);
                continue;
            }
            tile.configRaw = encodeTypeIOPoint2(p2.dx, p2.dy);
            if (tile.blockName === "mass-driver") nbMdPatched++;
            else nbBrPatched++;
        }

        for (const pr of procList) {
            const tile = tileMap.get(`${pr.tile_x},${pr.tile_y}`);
            if (!tile) {
                console.warn(`[PATCH] Processeur introuvable @ (${pr.tile_x},${pr.tile_y}) [${pr.role}]`);
                continue;
            }
            if (pr.block && tile.blockName !== pr.block) {
                console.warn(`[PATCH] Bloc différent en (${pr.tile_x},${pr.tile_y}): attendu ${pr.block}, trouvé ${tile.blockName}`);
                continue;
            }
            tile.configRaw = encodeLogicBlockConfig(pr.mlog, pr.links || []);
            nbProcPatched++;
        }

        const finalBuf = serializeMsch(sch);
        writeFileSync(mschPath, finalBuf);

        // Auto-vérification binaire immédiate (décompression complète du .msch écrit)
        const check = parseMsch(readFileSync(mschPath));
        const checkMap = new Map(check.tiles.map(t => [`${t.x},${t.y}`, t]));
        for (const pr of procList) {
            const t = checkMap.get(`${pr.tile_x},${pr.tile_y}`);
            if (t) {
                const dec = decodeLogicBlockConfig(t.configRaw);
                if (dec.version !== 1 || dec.links.length !== (pr.links || []).length || dec.code !== pr.mlog) {
                    throw new Error(`Échec d'auto-vérification binaire sur le processeur ${pr.role} !`);
                }
            }
        }

        console.log(
            `OK patch binaire .msch vérifié : ${nbMdPatched} Mass Drivers reliés, ` +
            `${nbBrPatched} ponts explicites reliés, ${nbProcPatched} processeurs (.mlog + liens) encodés`
        );
    }
}

const size = readFileSync(mschPath).length;
console.log("OK msch écrit : " + mschPath + " (" + size + " octets)");
