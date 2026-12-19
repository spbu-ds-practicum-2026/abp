use ring::aead::{AES_256_GCM, Aad, LessSafeKey, Nonce, UnboundKey};
use ring::pbkdf2::{self, PBKDF2_HMAC_SHA256};
use ring::rand::{SecureRandom, SystemRandom};
use ring::signature::{Ed25519KeyPair, KeyPair};
use rustix::termios::{LocalModes, OptionalActions, Termios, tcgetattr, tcsetattr};
use std::fs::{self, File, OpenOptions};
use std::io::{self, BufRead, BufReader, Write};
use std::num::NonZeroU32;
use std::path::{Path, PathBuf};
use tempfile::NamedTempFile;
use zeroize::Zeroizing;

const WALLET_HEADER: &[u8] = b"PMWALLET\x01";
const SALT_LEN: usize = 16;
const NONCE_LEN: usize = 12;
const PASSWORD_ROUNDS: NonZeroU32 = NonZeroU32::new(600_000).unwrap();

pub struct KeychainStore {
    file: PathBuf,
}

impl KeychainStore {
    pub fn new(file: PathBuf) -> Self {
        Self { file }
    }

    pub fn empty(&self) -> io::Result<bool> {
        match fs::symlink_metadata(&self.file) {
            Ok(metadata) if metadata.is_file() => Ok(metadata.len() == 0),
            Ok(_) => Err(io::Error::other("key path must be a regular file")),
            Err(err) if err.kind() == io::ErrorKind::NotFound => Ok(true),
            Err(err) => Err(err),
        }
    }

    fn write(&self, key: &[u8], replace_empty: bool) -> io::Result<()> {
        if key.is_empty() {
            return Err(io::Error::new(io::ErrorKind::InvalidInput, "key is empty"));
        }
        if !self.empty()? {
            return Err(self.already_exists());
        }

        let parent = self
            .file
            .parent()
            .filter(|path| !path.as_os_str().is_empty())
            .unwrap_or(Path::new("."));
        let mut pending = NamedTempFile::new_in(parent)?;
        pending.write_all(key)?;
        pending.as_file().sync_all()?;

        if !replace_empty {
            pending.persist_noclobber(&self.file)?;
            return Ok(());
        }

        match OpenOptions::new().read(true).write(true).open(&self.file) {
            Ok(file) => {
                file.lock()?;
                // Another writer may have replaced the empty file while we waited.
                if !self.empty()? {
                    return Err(self.already_exists());
                }
                pending.persist(&self.file)?;
            }
            Err(err) if err.kind() == io::ErrorKind::NotFound => {
                pending.persist_noclobber(&self.file)?;
            }
            Err(err) => return Err(err),
        }

        Ok(())
    }

    pub fn create_key(&self, password: &str) -> io::Result<Ed25519KeyPair> {
        self.generate_key(password, true)
    }

    pub fn create_new_key(&self, password: &str) -> io::Result<Ed25519KeyPair> {
        self.generate_key(password, false)
    }

    fn generate_key(&self, password: &str, replace_empty: bool) -> io::Result<Ed25519KeyPair> {
        let rng = SystemRandom::new();
        let key = Ed25519KeyPair::generate_pkcs8(&rng)
            .map_err(|_| io::Error::other("could not generate wallet key"))?;
        self.store_key(key.as_ref(), password, replace_empty)
    }

    fn store_key(
        &self,
        key: &[u8],
        password: &str,
        replace_empty: bool,
    ) -> io::Result<Ed25519KeyPair> {
        if password.is_empty() {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "password is empty",
            ));
        }
        let rng = SystemRandom::new();
        let key_pair = self.decode_key(key)?;
        let mut salt = [0; SALT_LEN];
        let mut nonce = [0; NONCE_LEN];
        rng.fill(&mut salt)
            .and_then(|_| rng.fill(&mut nonce))
            .map_err(|_| io::Error::other("could not generate wallet encryption parameters"))?;
        let mut encrypted_key = Zeroizing::new(key.to_vec());
        wallet_cipher(password, &salt)
            .seal_in_place_append_tag(
                Nonce::assume_unique_for_key(nonce),
                Aad::from(WALLET_HEADER),
                &mut *encrypted_key,
            )
            .map_err(|_| io::Error::other("could not encrypt wallet key"))?;
        let file = [WALLET_HEADER, &salt, &nonce, &encrypted_key].concat();
        self.write(&file, replace_empty)?;
        Ok(key_pair)
    }

    pub fn read_key(&self, password: &str) -> io::Result<Ed25519KeyPair> {
        if self.empty()? {
            return Err(io::Error::new(
                io::ErrorKind::NotFound,
                format!("no wallet key in {}", self.file.display()),
            ));
        }
        let mut file = Zeroizing::new(fs::read(&self.file)?);
        let header_len = WALLET_HEADER.len() + SALT_LEN + NONCE_LEN;
        if !file.starts_with(WALLET_HEADER) || file.len() < header_len + AES_256_GCM.tag_len() {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "invalid encrypted wallet file",
            ));
        }
        let (header, encrypted_key) = file.split_at_mut(header_len);
        let (salt, nonce) = header[WALLET_HEADER.len()..].split_at(SALT_LEN);
        let nonce =
            Nonce::try_assume_unique_for_key(nonce).expect("wallet nonce has a fixed length");
        let key = wallet_cipher(password, salt)
            .open_in_place(nonce, Aad::from(WALLET_HEADER), encrypted_key)
            .map_err(|_| {
                io::Error::new(
                    io::ErrorKind::InvalidData,
                    "wrong password or damaged wallet",
                )
            })?;
        self.decode_key(key)
    }

    fn decode_key(&self, key: &[u8]) -> io::Result<Ed25519KeyPair> {
        Ed25519KeyPair::from_pkcs8_maybe_unchecked(key).map_err(|err| {
            io::Error::new(
                io::ErrorKind::InvalidData,
                format!("invalid wallet key in {}: {err}", self.file.display()),
            )
        })
    }

    fn already_exists(&self) -> io::Error {
        io::Error::new(
            io::ErrorKind::AlreadyExists,
            format!("wallet key already exists in {}", self.file.display()),
        )
    }
}

fn wallet_cipher(password: &str, salt: &[u8]) -> LessSafeKey {
    let mut key = [0; 32];
    pbkdf2::derive(
        PBKDF2_HMAC_SHA256,
        PASSWORD_ROUNDS,
        salt,
        password.as_bytes(),
        &mut key,
    );
    LessSafeKey::new(UnboundKey::new(&AES_256_GCM, &key).expect("AES-256 key has a fixed length"))
}

pub fn public_key(key: &Ed25519KeyPair) -> &[u8] {
    key.public_key().as_ref()
}

pub fn prompt_password(prompt: &str) -> io::Result<String> {
    if let Some(path) = std::env::var_os("PMWALLET_PASSWORD_FILE") {
        use std::os::unix::fs::PermissionsExt;
        let metadata = fs::metadata(&path)?;
        if !metadata.is_file() || metadata.permissions().mode() & 0o077 != 0 {
            return Err(io::Error::other(
                "password file must be private to its owner",
            ));
        }
        let mut password = fs::read_to_string(path)?;
        while password.ends_with('\n') || password.ends_with('\r') {
            password.pop();
        }
        return Ok(password);
    }
    let mut tty = OpenOptions::new().read(true).write(true).open("/dev/tty")?;
    let original = tcgetattr(&tty)?;
    let mut hidden = original.clone();
    hidden.local_modes.remove(LocalModes::ECHO);
    tcsetattr(&tty, OptionalActions::Now, &hidden)?;
    let restore = RestoreTerminal {
        tty: &tty,
        original,
    };

    let mut output = &tty;
    write!(output, "{prompt}")?;
    output.flush()?;
    let mut password = String::new();
    BufReader::new(&tty).read_line(&mut password)?;
    drop(restore);
    writeln!(tty)?;
    if password.ends_with('\n') {
        password.pop();
        if password.ends_with('\r') {
            password.pop();
        }
    }
    Ok(password)
}

struct RestoreTerminal<'a> {
    tty: &'a File,
    original: Termios,
}

impl Drop for RestoreTerminal<'_> {
    fn drop(&mut self) {
        let _ = tcsetattr(self.tty, OptionalActions::Now, &self.original);
    }
}
