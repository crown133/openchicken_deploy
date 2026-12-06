//! Startup observation only. Ordinary Protocol 2 Sync Read (0x82) gives each
//! responder its own ID and CRC, even when another requested motor is absent.
use super::{decode_joint, ids, slot, READ_TIMEOUT};
use crate::model::NUM_JOINTS;
use serialport::{ClearBuffer, SerialPort};
use std::{io, time::Instant};

const HEADER: [u8; 4] = [0xff, 0xff, 0xfd, 0];
const WIDTH: usize = 12;
pub type Readings = [Option<(f64, f64, f64)>; NUM_JOINTS];

fn crc(data: &[u8]) -> u16 {
    let mut sum = 0u16;
    for &byte in data {
        sum ^= u16::from(byte) << 8;
        for _ in 0..8 {
            sum = if sum & 0x8000 != 0 { (sum << 1) ^ 0x8005 } else { sum << 1 };
        }
    }
    sum
}

fn collect(buffer: &mut Vec<u8>, mouth: bool, values: &mut Readings) {
    while buffer.len() >= 7 {
        if !buffer.starts_with(&HEADER) {
            buffer.remove(0);
            continue;
        }
        let length = u16::from_le_bytes([buffer[5], buffer[6]]) as usize;
        // Instruction, error, 12 data bytes, possible byte stuffing, and CRC.
        if !(4..=WIDTH + 4 + (WIDTH + 2) / 3).contains(&length) {
            buffer.remove(0);
            continue;
        }
        let end = 7 + length;
        if buffer.len() < end { break; }
        let tail = end - 2;
        if crc(&buffer[..tail]) != u16::from_le_bytes([buffer[tail], buffer[tail + 1]]) {
            buffer.remove(0);
            continue;
        }
        let id = buffer[4];
        if buffer[7] == 0x55 && buffer[8] & 0x7f == 0
            && let Some(index) = ids(mouth).iter().position(|&requested| requested == id)
        {
            let mut data = Vec::with_capacity(WIDTH);
            let mut i = 9;
            while i < tail {
                if buffer[i..tail].starts_with(&[0xff, 0xff, 0xfd, 0xfd]) {
                    data.extend_from_slice(&[0xff, 0xff, 0xfd]);
                    i += 4;
                } else {
                    data.push(buffer[i]);
                    i += 1;
                }
            }
            if data.len() == WIDTH {
                values[slot(index, mouth)] = Some(decode_joint(&data));
            }
        }
        buffer.drain(..end);
    }
}

pub(super) fn read(port: &mut dyn SerialPort, mouth: bool) -> io::Result<Readings> {
    let requested = ids(mouth);
    // These fixed register bytes and the configured XL330 IDs need no stuffing.
    let mut packet = vec![0xff, 0xff, 0xfd, 0, 0xfe, (7 + requested.len()) as u8, 0,
                          0x82, 124, 0, WIDTH as u8, 0];
    packet.extend_from_slice(requested);
    packet.extend_from_slice(&crc(&packet).to_le_bytes());
    port.clear(ClearBuffer::Input)?;
    port.set_timeout(READ_TIMEOUT)?;
    port.write_all(&packet)?;
    let deadline = Instant::now() + READ_TIMEOUT;
    let mut buffer = Vec::new();
    let mut chunk = [0u8; 256];
    let mut values = [None; NUM_JOINTS];
    while values.iter().flatten().count() < requested.len() {
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() { break; }
        port.set_timeout(remaining)?;
        match port.read(&mut chunk) {
            Ok(0) => break,
            Ok(n) => {
                buffer.extend_from_slice(&chunk[..n]);
                collect(&mut buffer, mouth, &mut values);
            }
            Err(e) if e.kind() == io::ErrorKind::TimedOut => break,
            Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
            Err(e) => return Err(e),
        }
    }
    Ok(values)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn status(id: u8, error: u8, block: [u8; WIDTH]) -> Vec<u8> {
        let mut body = vec![0x55, error];
        for byte in block {
            body.push(byte);
            if body.ends_with(&[0xff, 0xff, 0xfd]) { body.push(0xfd); }
        }
        let mut bytes = HEADER.to_vec();
        bytes.extend([id, (body.len() + 2) as u8, 0]);
        bytes.extend(body);
        bytes.extend(crc(&bytes).to_le_bytes());
        bytes
    }

    #[test]
    fn replies_are_matched_by_id_after_stuffing_crc_checks_and_short_reads() {
        assert_eq!(crc(&[0xff, 0xff, 0xfd, 0, 1, 3, 0, 1]), 0x4e19);
        let mut block = [0; WIDTH];
        block[2..5].copy_from_slice(&[0xff, 0xff, 0xfd]);
        let mut corrupt = status(21, 0, block);
        *corrupt.last_mut().unwrap() ^= 1;
        let packets = [
            status(31, 0x80, block), corrupt, status(22, 1, block),
            status(34, 0, block), status(20, 0, [0; WIDTH]), status(31, 0x80, block),
        ].concat();
        let mut values = [None; NUM_JOINTS];
        let mut buffer = vec![0x12, 0xff];
        for chunk in packets.chunks(3) {
            buffer.extend_from_slice(chunk);
            collect(&mut buffer, false, &mut values);
        }
        for (index, id) in crate::model::JOINT_IDS.iter().enumerate() {
            let expected = match id {
                20 => Some(decode_joint(&[0; WIDTH])),
                31 => Some(decode_joint(&block)),
                _ => None,
            };
            assert_eq!(values[index], expected, "ID {id}");
        }
    }
}
