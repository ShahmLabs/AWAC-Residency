"""Install the reviewed 27B memory-pressure policy in committed Maintenance."""
from activate_native_fenced import STATE, install_reviewed_controller_sources


LAUNCHER = '11E4C6D0440D0FB19FD68ADEDDB307F0816BFB6AFC49FD0D5F28FC0902061178'
PINS = (
    ('residency_requests', '3B8928AF445399AD2D310D5913EA13088B60833FE6DE7EC1C5CF2FA9047EE592',
     'F8A6DF85BFA9B17F512475AA7EBA679D39BCFDC7EF86A44507258BDC4FFD8D60'),
    ('residency_runtime', 'D7376CA3DC653D1DA9DB65588E831EBFF1FD707B0923CBC984DDD4A952DD769D',
     '3B51E9143561881B6AE57F11C012D67C533C7DCF29CF26F4B9D82BCA1C2EDD84'),
    ('production_native_factory', 'F8D935EB680F5D852E18A0B7E6904E59B3966B592A03CE30268F44154C8791F9',
     '08EF9973DDAD2AB6A3B7E004B9CD0049D633CC1048DBEA6397AD4067BA8CDC81'),
    ('gateway', 'FFB01EC541C603AECF3999D4C1F0B3E459168EB40142B9C18581A0CB242C0F09',
     'C48B3CB26EC5FC1CF88F666F39D0CDF62C0AB99A1CA675C89BFA2271E4DC05E6'),
)


if __name__ == '__main__':
    sources = tuple((STATE / 'code' / (name + '.py'), name + '.py', before, after, 1)
                    for name, before, after in PINS)
    whisper_paused = (STATE.parent / 'gaming-whispersubs-pause.json').is_file()
    print(install_reviewed_controller_sources(
        sources, LAUNCHER, '27b-pressure', closed_gates={'photoprism': True, 'hevc': False, 'whisper': whisper_paused}))
