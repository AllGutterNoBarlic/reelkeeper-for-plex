<p align="center">
  <img src="docs/media/banner.webp" alt="Reelkeeper for Plex: keeps track of your movies, so Plex can play them">
</p>

<p align="center">
  <a href="https://github.com/AllGutterNoBarlic/reelkeeper-for-plex/actions/workflows/build.yml"><img src="https://github.com/AllGutterNoBarlic/reelkeeper-for-plex/actions/workflows/build.yml/badge.svg" alt="Build"></a>
  <a href="https://github.com/AllGutterNoBarlic/reelkeeper-for-plex/releases/latest"><img src="https://img.shields.io/github/v/release/AllGutterNoBarlic/reelkeeper-for-plex" alt="Latest release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue" alt="MIT License"></a>
</p>

Reelkeeper finds your movies and shows wherever they are, tells you what Plex has lost track of, and adds finished downloads to Plex by itself. You only open Plex to watch.

<p align="center">
  <img src="docs/media/fix.webp" width="780" alt="Six movies are marked “Drive letter changed”. In Folders, Reelkeeper shows that E:\Movies is now F:\Movies. One click on “Fix in Plex” and all six are back. Then a new movie arrives and is added to Plex by itself.">
</p>
<p align="center"><sub>A made-up library on a pretend PC, with the waiting cut short. The posters are real ones from 1919 to 1928, now in the <a href="docs/posters.md">public domain</a>.</sub></p>

- **Lost movies, found.** Changed drive letter, moved file or unplugged drive: Reelkeeper says which it is, and fixes most of them in one click.
- **New downloads, added.** They go to Plex when they're finished, and Reelkeeper confirms when Plex has them.
- **Everything in one window.** Your whole Plex library with its posters, searchable by title, actor or genre.
- **Share one movie.** The friends you invite see only the movies you pick.

## Download

You need Windows 10 or 11, with Plex Media Server on the same PC and under the same Windows account.

1. Get `Reelkeeper.zip` from [Releases](../../releases/latest) and unzip it.
2. Open `Reelkeeper.exe`. It isn't code-signed, so Windows may say it protected your PC: choose **More info**, then **Run anyway**.
3. Choose what it may do by itself, and press **Start**.

There's no login and nothing to set up. Reelkeeper finds the Plex on your PC by itself, and changes nothing in it until you press **Start**.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/media/welcome-dark.webp">
    <img src="docs/media/welcome-light.webp" width="700" alt="The first start: “It found 11 titles in Plex and 3 folders to check for new files. Nothing in Plex has been changed.” Below it are two choices, a Start button and the posters.">
  </picture>
</p>

## Using it

| When this happens | Do this |
| --- | --- |
| A drive has a new letter, or you moved your movies | Open **Folders** and press **Fix in Plex** |
| You moved only some of them | Press **Search every drive**, then open **Folders** and add their new folder |
| A movie won't play | Click its poster. It says whether the file moved, its drive is unplugged, or it's gone |
| A download has finished | Nothing. **New files** tells you when Plex has it |
| Plex doesn't know a folder | Open **Folders** and add it to your movies or shows |
| You can't find a file anywhere | Type its name, then press **Search every drive** |
| Plex lists something twice, as a movie and as a show | Nothing. Reelkeeper hides the wrong one |
| A friend wants to see a movie | Click its poster, then **Share** |

Closing the window leaves Reelkeeper in the notification area, where it keeps adding new files. Right-click its icon to quit.

### New downloads

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/media/new-dark.webp">
    <img src="docs/media/new-light.webp" width="700" alt="New files: The Navigator and 15 episodes of The Master Mystery are confirmed in Plex. The Bat has just arrived and goes to Plex in about 2 minutes. The Lost World is in a folder Plex does not watch.">
  </picture>
</p>

A download goes to Plex once nothing has written to it for two minutes. If something is waiting, this page says why.

<details>
<summary>Exactly when a file is added</summary>
<br>

Reelkeeper checks every five minutes, and every minute or less while something is arriving. A file is added when it

- is a movie over 150 MB or an episode over 50 MB,
- has been unchanged for two minutes, or ten if another program still has it open for writing,
- has no unwritten gaps, and isn't in a `temp` or `incomplete` folder,
- is in a folder that Plex watches for that type, and nothing else in its own folder is still downloading.

Plex scans whole folders, so a season goes to Plex when its last episode has arrived. **Add to Plex** adds a file at once. After three scans that don't add it, a file is marked as skipped by Plex.

A paused download can look finished after those two or ten minutes, if your download app has no temp folder and leaves no gaps.

</details>

### Sharing one movie

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/media/share-dark.webp">
    <img src="docs/media/share-light.webp" width="700" alt="The card of The General after pressing Share. It is now in the “Shared with friends” library, and four short steps show how to invite a friend in Plex.">
  </picture>
</p>

**Share** puts the movie in a separate Plex library, "Shared with friends". Invite a friend to that library once, and they see every movie you share from then on, and nothing else. The file isn't copied or moved. Plex itself sends the invite, and Reelkeeper opens the right page for you.

A movie can only be shared if it has a folder of its own, named after it.

## What it changes

- **Your video files: nothing.** They're only read. Nothing is moved, renamed or deleted.
- **Plex's folders** change only when you press a button in **Folders**. Reelkeeper checks the result, and puts the old list back if Plex didn't accept it. An old location can be removed only once Plex has its files at the new one.
- **New files** are added by Plex's own scanner.
- **Double listings** go into a Plex collection that hides them, such as "Movies (watch in Movies)". Delete that collection to undo it.

<details>
<summary>The details</summary>
<br>

- If Plex doesn't recognize a new title, Reelkeeper applies Plex's own suggestion when the name and year match the file. Without a year, the name must have only one match.
- Double listings happen when movies and shows share a folder. If you delete the collection, it isn't made again for those titles.
- When changing library folders, Reelkeeper sends Plex every existing folder again, because Plex wants the full list. The last 20 changes are kept in its catalog.
- If a drive letter changes, Reelkeeper updates "Shared with friends" by itself.
- Plex's database is only ever read.

</details>

## Privacy

- No account, no tracking, and nothing is uploaded. Reelkeeper talks only to the Plex on your PC.
- It uses the key that Plex keeps on your PC for local tools. The key is sent only to that Plex, and never stored or logged.
- The Reelkeeper page can only be opened from your PC.
- The only website it opens is Plex's own, such as the invite page when you share a movie.

## Troubleshooting

- **It can't find Plex.** Plex Media Server has to be on this PC, under the same Windows account. A Plex on a NAS, a Mac or another computer isn't supported.
- **A movie says "Not found".** Connect the drive it was on, or press **Search every drive**. If a whole Plex folder is gone, Reelkeeper does that search once by itself.
- **Files on a network folder aren't added.** They show up if Plex has them, but Reelkeeper doesn't look for new files there.
- **It opens in your browser instead of a window.** Your PC doesn't have Microsoft's [WebView2](https://developer.microsoft.com/microsoft-edge/webview2/), which Windows 11 and most Windows 10 PCs do. Everything still works.
- **Your antivirus blocks it.** New programs without a code signature are sometimes flagged by mistake. Check your download against `SHA256SUMS.txt` on the release page with `Get-FileHash Reelkeeper.zip`.
- **Something else?** [Open an issue](../../issues/new/choose).

## More

- **Start with Windows.** Press Win + R, type `shell:startup`, and put a shortcut to `Reelkeeper.exe` in the folder that opens.
- **Update it.** Quit Reelkeeper and replace its folder with the one from the new zip. Your choices are kept.
- **Move it.** Move the whole folder. `Reelkeeper.exe` needs the files beside it.
- **Remove it.** Quit Reelkeeper and delete its folder, then `%LOCALAPPDATA%\Reelkeeper`. If you no longer want them, delete the "Shared with friends" library and the "(watch in ...)" collections in Plex.
- **Build it yourself.** `build.ps1` runs the tests and builds the app, and needs Python 3.12 or newer. `python app.py` runs it without building.
- **Give your copy its own name.** Copy the folder `brand` to `mybrand`, change the name, logo and colors in there, and run `build.ps1`. Git ignores `mybrand`.

## License

[MIT](LICENSE). Plex is a trademark of Plex, Inc. Reelkeeper is an unofficial project, not made by or connected with them.
