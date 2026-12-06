# Duckify
An audio application, with the primary purpose of automatically ducking applications with priority

# Features
![Project Screenshot](images/DUCKIFYScreenshot.png)

Duckify provides several features for audio
- **Priority-Based Audio Ducking:** based on a priority, higher apps duck apps below them,
meaning top apps do not get ducked.
- **Per-App Volume Control:** adjust each app's un-ducked volume in Duckify; changes made in
  the Windows volume mixer are reflected in the app's slider, and ducking always restores to
  the tracked volume baseline.
- **Customizable Ducking Time:** the time in milliseconds to fade the volume of the application.
- **Fade-Back Delay:** hold ducked apps at the reduced volume for a configurable interval before they fade back.
- **Focus Mode:** mute applications that are not the focused window.
- **Monitor-based audio routing:** choose an output device based on the monitor containing each app's window.
  Windows routes audio per application/process, so separate windows of the same app cannot use different outputs.
  Duckify uses the app's foreground window when focused, otherwise its largest visible window. Some apps may need
  their audio stream restarted before a route change takes effect.

# Running and Building
The current version of the code is designed for Windows only. There are plans to support cross-platform
But right now, it uses a ton of Windows specific packages and library. To run the application from source on Windows:
```
pip install -r requirements.txt
python main.py
```

The application is built using pyinstaller.
```
pyinstaller --clean main.spec
```

# Use of AI Disclosure
The use of GitHub Copilot was used to "vibe-code" the visual style, fix bugs, and help develop logic.
Although, human written code was also made for this project.

# Hi there.
You made it to the bottom of the readme file, it felt too empty to put nothing here, 
But I didn't know what to add. So... I hope you have a nice day.
