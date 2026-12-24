### Fixed — separate native parking for each new host update

Two consecutive host updates can stop a consumer with the same installed definition. Once this fix is installed, new updates bind each parked before-image to the owning request so a retained file from an earlier update cannot block them. Existing frozen requests keep their original parking paths. The next update retires verified before-images from its completed predecessor. The update that installs this fix still uses the previous updater to stop consumers. An existing parking collision needs separate recovery.
