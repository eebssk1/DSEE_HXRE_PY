"""Launch the desktop UI without importing Tk in spawned audio workers."""

if __name__ == "__main__":
    from multiprocessing import freeze_support

    freeze_support()
    from .gui import main

    main()
