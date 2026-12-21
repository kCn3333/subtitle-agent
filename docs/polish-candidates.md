# Kwalifikacja polskich napisów

W trybie `PREPARE_SYNC` dla filmu i katalogu log podaje osobno liczbę dołączonych plików PL i liczbę plików dostępnych dla AI. Do synchronizacji przez AI można wybrać SRT lub ASS z `eligibleByDefault=true` i `exportPurpose=SYNCHRONIZATION`. Wybór automatyczny preferuje SRT. Pliki z `eligibleByDefault=false` pozostają poza wyborem automatycznym i ręcznym w AI, nawet jeśli trafiły do ZIP-a jako `MANUAL_REVIEW`.

## Przekroczenie czasu filmu

Gdy ostatni wpis wykracza poza film o więcej niż 5 s, pojawia się ostrzeżenie. Powyżej większej z dwóch wartości, 60 s lub 3% czasu filmu, kandydat otrzymuje `reasonCode=RAW_TIMING_OVERRUN` i `timingCompatibility=UNKNOWN`. Samo przekroczenie nie obniża punktacji ani nie blokuje synchronizacji.

Dla S18E01 film trwa 3 624 618 ms, a napisy kończą się w 3 735 483 ms. Manifest zapisuje `endOverrunSeconds=110.865`. W `compatibilityWarnings`, `REQUEST.md` i panelu AI pojawia się komunikat.

> Napisy kończą się 110,865 s po filmie. Synchronizacja może wymagać korekty tempa lub przesunięcia

Przy jednoznacznej referencji tekstowej ENG i trzech identycznych, poprawnych SRT z `identityMatch.status=MATCH` i `identityMatch.automatic=true` paczka osiąga `WORKPACK_READY`. Każdy plik można wybrać oddzielnie. Dopasowanie nazwy nie potwierdza zgodności treści ani kompletności. Pozostają `contentCompatibility=UNDETERMINED` i `completeness=UNVERIFIED`. Ewentualna hipoteza `proposedCorrectedRange` nie zmienia źródła.

## Pozostałe warunki

Napisy z innego odcinka są pomijane. Niejednoznaczna tożsamość i wyniki AI wykluczają plik z wyboru. Brak wymaganej referencji lub kwalifikującego się kandydata nadal skutkuje `WORKPACK_INCOMPLETE`, a referencja graficzna wymagająca OCR pozostaje w stanie `NEEDS_OCR`. W katalogu gotowość do AI jest sprawdzana osobno dla każdego filmu.

Manifest `subtitle-workpack-v2` identyfikuje pliki przez `archiveName`, `originalName` i `sha256`, podaje także `cueCount` i `identityMatch`. Starsze paczki bez pól kwalifikacji zachowują wcześniejsze zasady. Aby ponownie ocenić pliki w paczce z zapisaną blokadą, zbuduj ją ponownie.
