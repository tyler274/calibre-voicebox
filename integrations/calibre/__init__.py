from calibre.customize import InterfaceActionBase


class VoiceboxPlugin(InterfaceActionBase):
    name = 'Send to Voicebox'
    description = 'Turn a book into a chaptered M4B using local Voicebox speech.'
    supported_platforms = ['windows', 'osx', 'linux']
    author = 'Voicebox'
    version = (1, 1, 0)
    minimum_calibre_version = (7, 0, 0)
    actual_plugin = 'calibre_plugins.voicebox.action:SendToVoicebox'
