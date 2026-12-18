use super::browser::Browser;
use std::path::{Component, Path, PathBuf};
use zeroize::Zeroizing;

pub(super) struct NewKey {
    pub browser: Browser,
    pub name: String,
    pub password: Zeroizing<String>,
    pub confirmation: Zeroizing<String>,
    pub field: usize,
    pub error: Option<String>,
}

impl NewKey {
    pub fn new(browser: Browser) -> Self {
        Self {
            browser,
            name: String::new(),
            password: Zeroizing::default(),
            confirmation: Zeroizing::default(),
            field: 0,
            error: None,
        }
    }

    pub fn input(&mut self) -> &mut String {
        match self.field {
            0 => &mut self.name,
            1 => &mut self.password,
            _ => &mut self.confirmation,
        }
    }

    pub fn path(&self) -> Result<PathBuf, &'static str> {
        let name = self.name.trim();
        let mut parts = Path::new(name).components();
        if !matches!(parts.next(), Some(Component::Normal(_)))
            || parts.next().is_some()
            || name.contains('/')
        {
            return Err("Enter a file name in this directory.");
        }
        if self.password.is_empty() {
            return Err("Enter a password.");
        }
        if *self.password != *self.confirmation {
            return Err("The passwords differ.");
        }
        Ok(self.browser.directory.join(name))
    }
}
