use ratatui::crossterm::event::KeyCode;
use std::{
    io,
    path::{Path, PathBuf},
};

pub(super) struct Entry {
    pub path: PathBuf,
    pub directory: bool,
}

pub(super) struct Browser {
    pub directory: PathBuf,
    pub entries: Vec<Entry>,
    pub cursor: usize,
    pub error: Option<String>,
}

impl Browser {
    pub fn new(path: &Path) -> Self {
        let directory = path
            .parent()
            .filter(|parent| !parent.as_os_str().is_empty())
            .unwrap_or(Path::new("."));
        let directory = directory
            .canonicalize()
            .unwrap_or_else(|_| directory.to_owned());
        let mut browser = Self {
            directory: directory.clone(),
            entries: Vec::new(),
            cursor: 0,
            error: None,
        };
        browser.open(directory);
        browser
    }

    fn open(&mut self, directory: PathBuf) {
        match entries(&directory) {
            Ok(entries) => {
                self.directory = directory;
                self.entries = entries;
                self.cursor = 0;
                self.error = None;
            }
            Err(error) => self.error = Some(error.to_string()),
        }
    }

    pub fn handle_key(&mut self, key: KeyCode) -> Option<PathBuf> {
        match key {
            KeyCode::Up | KeyCode::Char('k') => self.cursor = self.cursor.saturating_sub(1),
            KeyCode::Down | KeyCode::Char('j') => {
                self.cursor = (self.cursor + 1).min(self.entries.len().saturating_sub(1))
            }
            KeyCode::Backspace | KeyCode::Left | KeyCode::Char('h') => {
                if let Some(parent) = self.directory.parent() {
                    self.open(parent.to_owned());
                }
            }
            KeyCode::Right | KeyCode::Char('l') | KeyCode::Enter => {
                let entry = self.entries.get(self.cursor)?;
                let path = entry.path.clone();
                if entry.directory {
                    self.open(path);
                } else if key == KeyCode::Enter {
                    if path.is_file() {
                        return Some(path);
                    }
                    self.error = Some("The file is no longer available.".into());
                }
            }
            _ => {}
        }
        None
    }
}

fn entries(directory: &Path) -> io::Result<Vec<Entry>> {
    let mut entries = directory
        .read_dir()?
        .filter_map(Result::ok)
        .filter_map(|entry| {
            let kind = entry.file_type().ok()?;
            let path = entry.path();
            let directory = kind.is_dir();
            (directory || kind.is_file()).then_some(Entry { path, directory })
        })
        .collect::<Vec<_>>();
    entries.sort_by(|a, b| {
        b.directory
            .cmp(&a.directory)
            .then_with(|| a.path.cmp(&b.path))
    });
    if let Some(parent) = directory.parent() {
        entries.insert(
            0,
            Entry {
                path: parent.to_owned(),
                directory: true,
            },
        );
    }
    Ok(entries)
}
