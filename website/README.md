# Duckify
An audio application, with the primary purpose of automatically ducking applications with priority

# Features
![Project Screenshot](images/DUCKIFYScreenshot.png)

Duckify provides several features for audio
- **Priority-Based Audio Ducking:** based on a priority, higher apps duck apps below them,
meaning top apps do not get ducked.
- **Customizable Ducking Time:** the time in milliseconds to fade the volume of the application.
- **Focus Mode:** mute applications that are not the focused window.

# features I plan to add
- Automatically switch the audio device of an application based on what monitor the window is on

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

# Hi there.
You made it to the bottom of the readme file, it felt too empty to put nothing here, 
But I didn't know what to add. So... I hope you have a nice day.
