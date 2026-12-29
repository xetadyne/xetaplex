// SPDX-License-Identifier: MIT

package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/binary"
	"errors"
	"hash/crc32"
	"math"
)

// sectorSize is the logical sector size of every image.
const sectorSize = 512

// alignment is the partition alignment. The space before the first partition
// and after the last one is also this large and holds the partition tables.
const alignment = 1 << 20

// entrySize is the size of one GPT partition entry.
const entrySize = 128

// tableSize covers the 128 partition entries that each GPT copy holds.
const tableSize = 128 * entrySize

// tailSize covers the backup entries and the backup header in the last sector.
const tailSize = tableSize + sectorSize

// paddingShift locates the padding count in the GPT attributes. The partition
// type defines the meaning of attribute bits 48 to 63.
const paddingShift = 48

// paddingMask selects the nine bits that hold a count from 0 to 511.
const paddingMask = sectorSize - 1

// partitionNames lists the partitions in disk order. Only root is optional.
var partitionNames = []string{"kernel", "initramfs", "root"}

// guid is a GPT identifier in its on-disk byte order.
type guid [16]byte

// bootType is b5c1e3f4-7a0d-4c62-9e1b-58d3a6f2c947, the type of the kernel and
// initramfs partitions. It defines attribute bits 48 to 56 as a padding count.
var bootType = guid{
	0xf4, 0xe3, 0xc1, 0xb5, 0x0d, 0x7a, 0x62, 0x4c,
	0x9e, 0x1b, 0x58, 0xd3, 0xa6, 0xf2, 0xc9, 0x47,
}

// linuxType is 0fc63daf-8483-4772-8e79-3d69d8477de4, the standard type for
// Linux filesystem data.
var linuxType = guid{
	0xaf, 0x3d, 0xc6, 0x0f, 0x83, 0x84, 0x72, 0x47,
	0x8e, 0x79, 0x3d, 0x69, 0xd8, 0x47, 0x7d, 0xe4,
}

// partition locates the exact content of one partition in bytes.
type partition struct {
	name   string
	offset int64
	size   int64
}

// layout describes a complete disk. Its identifier and the content sizes
// determine every byte outside the partitions.
type layout struct {
	id    guid
	size  int64
	parts []partition
}

// deriveID makes a stable version 8 UUID, so equal inputs give equal disks.
func deriveID(namespace, name string) guid {
	sum := sha256.Sum256([]byte(namespace + "\x00" + name))
	id := guid(sum[:16])

	// GPT stores the third field in little-endian order, which places the
	// version in byte 7. The variant stays in byte 8.
	id[7] = id[7]&0x0f | 0x80
	id[8] = id[8]&0x3f | 0x80
	return id
}

// alignUp rounds a byte offset up to the partition alignment.
func alignUp(n int64) int64 {
	return (n + alignment - 1) / alignment * alignment
}

// newLayout places two or three contents in order from the first aligned
// offset and leaves one aligned block for the backup table.
func newLayout(id guid, sizes []int64) layout {
	l := layout{id: id}
	offset := int64(alignment)
	for i, size := range sizes {
		l.parts = append(l.parts, partition{partitionNames[i], offset, size})
		offset = alignUp(offset + size)
	}
	l.size = offset + alignment
	return l
}

// entries renders the partition array shared by both GPT copies.
func (l layout) entries() []byte {
	table := make([]byte, tableSize)
	for i, p := range l.parts {
		entry := table[i*entrySize:][:entrySize]
		kind := bootType
		if p.name == "root" {
			kind = linuxType
		}
		id := deriveID(string(l.id[:]), p.name)
		copy(entry[0:], kind[:])
		copy(entry[16:], id[:])

		// The last sector and its padding count give the exact content size.
		end := p.offset + p.size
		last := (end - 1) / sectorSize
		padding := (last+1)*sectorSize - end
		binary.LittleEndian.PutUint64(entry[32:], uint64(p.offset/sectorSize))
		binary.LittleEndian.PutUint64(entry[40:], uint64(last))
		binary.LittleEndian.PutUint64(entry[48:], uint64(padding)<<paddingShift)

		// Partition names are ASCII, so each byte is one UTF-16LE unit.
		for j := range len(p.name) {
			entry[56+2*j] = p.name[j]
		}
	}
	return table
}

// header renders one GPT header. Its arguments are the sectors of this header,
// the other header and this copy's partition array.
func (l layout) header(entries []byte, self, other, table uint64) []byte {
	buf := make([]byte, sectorSize)
	total := uint64(l.size / sectorSize)
	copy(buf, "EFI PART")
	binary.LittleEndian.PutUint32(buf[8:], 0x00010000)
	binary.LittleEndian.PutUint32(buf[12:], 92)
	binary.LittleEndian.PutUint64(buf[24:], self)
	binary.LittleEndian.PutUint64(buf[32:], other)
	binary.LittleEndian.PutUint64(buf[40:], 2+tableSize/sectorSize)
	binary.LittleEndian.PutUint64(buf[48:], total-tailSize/sectorSize-1)
	copy(buf[56:], l.id[:])
	binary.LittleEndian.PutUint64(buf[72:], table)
	binary.LittleEndian.PutUint32(buf[80:], tableSize/entrySize)
	binary.LittleEndian.PutUint32(buf[84:], entrySize)
	binary.LittleEndian.PutUint32(buf[88:], crc32.ChecksumIEEE(entries))

	// The header checksum is computed while its own field is still zero.
	binary.LittleEndian.PutUint32(buf[16:], crc32.ChecksumIEEE(buf[:92]))
	return buf
}

// head renders everything before the first partition: the protective MBR, the
// primary GPT and zero padding.
func (l layout) head() []byte {
	buf := make([]byte, alignment)
	total := uint64(l.size / sectorSize)

	// The protective MBR covers the disk with one partition of type 0xee.
	mbr := buf[446:]
	copy(mbr, []byte{0, 0, 2, 0, 0xee, 0xff, 0xff, 0xff})
	binary.LittleEndian.PutUint32(mbr[8:], 1)
	binary.LittleEndian.PutUint32(mbr[12:], uint32(min(total-1, math.MaxUint32)))
	copy(buf[510:], []byte{0x55, 0xaa})

	// The primary header is in sector 1 and its entries start in sector 2.
	entries := l.entries()
	copy(buf[sectorSize:], l.header(entries, 1, total-1, 2))
	copy(buf[2*sectorSize:], entries)
	return buf
}

// tail renders the backup entries and header at the very end of the disk.
func (l layout) tail() []byte {
	total := uint64(l.size / sectorSize)
	entries := l.entries()
	header := l.header(entries, total-1, 1, total-tailSize/sectorSize)
	return append(entries, header...)
}

// parseLayout reads the untrusted start of a disk with the given total size.
// It takes only the disk identifier and content sizes from the table, then
// requires the rendered result to match. This checks the remaining fields,
// checksums, names, types and positions without separate rules for each.
func parseLayout(head []byte, size int64) (layout, error) {
	if len(head) != alignment {
		return layout{}, errors.New("incomplete partition table")
	}

	// Bound the sectors by the disk size before calculating byte sizes.
	var sizes []int64
	for i := range partitionNames {
		entry := head[2*sectorSize+i*entrySize:][:entrySize]
		if guid(entry[:16]) == (guid{}) {
			break
		}
		first := binary.LittleEndian.Uint64(entry[32:])
		last := binary.LittleEndian.Uint64(entry[40:])
		attributes := binary.LittleEndian.Uint64(entry[48:])
		if first > last || last >= uint64(size/sectorSize) {
			return layout{}, errors.New("partition outside the disk")
		}
		padding := int64(attributes >> paddingShift & paddingMask)
		sizes = append(sizes, int64(last-first+1)*sectorSize-padding)
	}
	if len(sizes) < 2 {
		return layout{}, errors.New("missing kernel or initramfs partition")
	}

	// Rebuild the disk start from those values and compare every byte.
	l := newLayout(guid(head[sectorSize+56:][:16]), sizes)
	if l.size != size || !bytes.Equal(l.head(), head) {
		return layout{}, errors.New("invalid primary partition table")
	}
	return l, nil
}

// checkTail compares the untrusted end of a disk with the backup GPT that its
// primary GPT implies.
func (l layout) checkTail(tail []byte) error {
	if !bytes.Equal(l.tail(), tail) {
		return errors.New("invalid backup partition table")
	}
	return nil
}
