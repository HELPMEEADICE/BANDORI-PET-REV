use std::fs::{self, File};
use std::io::{self, BufReader, Read};
use std::path::Path;

use flate2::CrcReader;
use lzma_rust2::LzmaReader;
use zipcore::{Archive, Compression, ReadOptions};

use super::ImportError;

const MAX_MEMBERS: usize = 10_000;
const MAX_UNCOMPRESSED_BYTES: u64 = 2 * 1024 * 1024 * 1024;

pub(super) fn extract(source: &Path, dest: &Path) -> Result<(), ImportError> {
    let input = File::open(source).map_err(ImportError::bad_zip)?;
    let options = ReadOptions::default().with_max_entry_size(Some(MAX_UNCOMPRESSED_BYTES));
    let mut archive = Archive::new_with_options(input, options).map_err(|error| match error {
        zipcore::Error::InvalidSignature => ImportError::BadZip { detail: None },
        error => ImportError::bad_zip(error),
    })?;
    if archive.len() > MAX_MEMBERS {
        return Err(ImportError::bad_zip("too many files in archive"));
    }
    let mut declared_size = 0u64;
    let mut outputs = Vec::with_capacity(archive.len());
    for entry in archive.entries() {
        let directory = entry.name().ends_with('/');
        if !directory {
            declared_size = declared_size.saturating_add(entry.uncompressed_size());
            if declared_size > MAX_UNCOMPRESSED_BYTES {
                return Err(ImportError::bad_zip("archive is too large when extracted"));
            }
        }
        let relative = entry
            .safe_path()
            .map_err(|_| ImportError::bad_zip("unsafe path in archive"))?;
        outputs.push((relative, directory));
    }

    // The destination is a private empty directory. ZIP mode bits are not
    // applied, so a stored symlink remains an ordinary file, as in zipfile.
    for (index, (relative, directory)) in outputs.into_iter().enumerate() {
        let output = dest.join(relative);
        if directory {
            fs::create_dir_all(output).map_err(ImportError::bad_zip)?;
            continue;
        }
        if let Some(parent) = output.parent() {
            fs::create_dir_all(parent).map_err(ImportError::bad_zip)?;
        }
        let mut file = File::create(output).map_err(ImportError::bad_zip)?;
        extract_entry(&mut archive, index, &mut file)?;
    }
    Ok(())
}

fn extract_entry(
    archive: &mut Archive<File>,
    index: usize,
    file: &mut File,
) -> Result<(), ImportError> {
    let entry = &archive.entries()[index];
    if entry.compression() != Compression::Lzma {
        let mut entry = archive.by_index(index).map_err(ImportError::bad_zip)?;
        // The reader checks each actual size and CRC as it reaches EOF.
        io::copy(&mut entry, file).map_err(ImportError::bad_zip)?;
        return Ok(());
    }

    // ZIP method 14 puts an LZMA version and property length before the raw
    // LZMA stream. Decode it here so large entries can be written incrementally.
    if entry.is_encrypted() {
        return Err(ImportError::bad_zip("encrypted ZIP entry"));
    }
    let size = entry.uncompressed_size();
    let crc = entry.crc32();
    let raw = archive.raw_reader(index).map_err(ImportError::bad_zip)?;
    copy_lzma(BufReader::new(raw), file, size, crc).map_err(ImportError::bad_zip)
}

fn copy_lzma(mut raw: impl Read, file: &mut File, size: u64, crc: u32) -> io::Result<()> {
    let invalid = |message| io::Error::new(io::ErrorKind::InvalidData, message);
    let mut header = [0; 9];
    raw.read_exact(&mut header)?;
    if u16::from_le_bytes([header[2], header[3]]) != 5 {
        return Err(invalid("Invalid ZIP LZMA properties"));
    }
    let properties = header[4];
    let dictionary = u32::from_le_bytes([header[5], header[6], header[7], header[8]]);
    // A back-reference cannot reach more bytes than this entry produces.
    let dictionary = dictionary.min(u32::try_from(size).unwrap_or(u32::MAX).max(4096));
    let decoder = LzmaReader::new_with_props(raw, size, properties, dictionary, None)?;
    let mut checked = CrcReader::new(decoder);
    if io::copy(&mut checked, file)? != size || checked.crc().sum() != crc {
        return Err(invalid("ZIP LZMA entry has an invalid size or CRC"));
    }
    Ok(())
}
